"""Durable, signed RunnerFact production and JetStream delivery.

This module is the only Custos boundary allowed to construct RunnerFact batches.
Engine adapters provide raw facts; this module owns stream sequencing, canonical
digests, signatures, durable retry, and the exact NATS subject.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import threading
import time
import unicodedata
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextlib import ExitStack, contextmanager, nullcontext
from copy import deepcopy
from dataclasses import asdict, dataclass
from dataclasses import field as dataclass_field
from datetime import UTC, datetime
from decimal import Context, Decimal, Inexact, InvalidOperation, Overflow, Rounded, localcontext
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol
from uuid import UUID, uuid4, uuid5

if TYPE_CHECKING:
    from custos.core.ledger_progress import WalletTrail
    from custos.core.local_runtime_state import RuntimeStoreIdentity
    from custos.core.okx_ledger_binding import OkxLedgerAccountBinding, OkxLedgerObservationOwner
    from custos.core.platform_process_fence import PlatformProcessLease
    from custos.core.reduce_only import ReduceOnly
    from custos.core.takeover_state import TakeoverBooks

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from custos.contracts.crucible_runner_safety_policy import (
    RunnerAggregateCapPolicyV1,
    VerifiedRunnerSafetyPolicy,
)
from custos.core.engine_protocol import EngineLifecycleAuthority, EngineStopBoundary
from custos.core.execution_history import attach_history_writer
from custos.core.log import get_logger
from custos.core.native_runtime_bundle import PAPERTRADE_HOLD_RUNTIME_DIGESTS
from custos.core.opening_observation import ObservabilityFactPlan
from custos.core.order_nonexecution import NativeDispatchAcknowledgement, NativeDispatchBinding
from custos.core.platform_execution_history import (
    PLATFORM_HISTORY_DDL,
    capture_platform_history,
    current_position_fills,
    install_platform_history,
    remember_platform_history_grant,
)
from custos.core.platform_process_identity import (
    OPENING_EXTENSION_MARKERS,
    PLATFORM_HISTORY_MARKER,
    PLATFORM_HISTORY_TABLES,
    PLATFORM_STATE_TABLES,
    REFUSAL_PENDING_STOP_TABLE,
    RUNNER_STATE_EXTENSION_DDL,
    PlatformFenceError,
    PlatformProcessBinding,
    PlatformProcessContext,
    PlatformProcessSnapshot,
    PlatformStorageSnapshot,
    platform_counter_triggers,
)
from custos.core.reservation_math import (
    PositionCostLot,
    allocate_fifo_cost,
    notional_limit_breach,
    released_position_cost,
    remaining_order_reservation,
)
from custos.core.runner_command_intake import (
    CommandIdentityDecision,
    CommandTerminalOutcome,
    CommandVerificationReceipt,
    CrucibleRunnerCommandAuthenticator,
    DesiredCommandRecord,
    DurableCommandOutcome,
    InboundCommandDisposition,
    VerifiedOpeningRelease,
    VerifiedRunnerCommand,
    classify_command_identity,
    compute_command_fingerprint,
)
from custos.core.runtime_identity import RuntimeIdentityError, validate_runtime_identity
from custos.core.utc_time import normalize_utc_timestamp, render_utc, utc_timestamp_key

RUNNER_FACT_SCHEMA_VERSION: Final = 1
RUNNER_FACT_SIGNING_DOMAIN: Final = b"CRUCIBLE-RUNNER-FACT-BATCH-V1\0"
RUNNER_STRATEGY_SIGNAL_SCHEMA_VERSION: Final = 1
RUNNER_STRATEGY_SIGNAL_SIGNING_DOMAIN: Final = b"CRUCIBLE-RUNNER-STRATEGY-SIGNAL-V1\0"
RUNNER_STRATEGY_SIGNAL_SIGNING_FIELDS: Final[tuple[str, ...]] = (
    "schema_version",
    "fact_id",
    "subject",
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
    "strategy_version",
    "instrument",
    "client_order_id",
    "timeframe",
    "direction",
    "occurred_at",
    "source_sequence",
    "input_digest",
    "trace_id",
    "key_id",
)
# The decision a signal may also carry. Each is optional and, when absent, is left
# out of the signed payload rather than written as null, so a signal without them
# signs the same bytes as before they existed.
RUNNER_STRATEGY_SIGNAL_DECISION_FIELDS: Final[tuple[str, ...]] = (
    "signal_id",
    "signal_event",
    "closed_reason",
    "signal_action",
    "target_quantity",
    "target_quantity_native",
    "target_quantity_multiplier",
    "target_notional",
    "target_notional_currency",
    "reversal_close_quantity",
    "reversal_close_quantity_native",
    "reversal_close_quantity_multiplier",
    "reversal_closes_signal_id",
    "arrival_price",
    "arrival_price_source",
    "arrival_observed_at",
    "reason_code",
    "reason_fields",
    "valid_until",
    "supersedes_signal_id",
    "residue_min_quantity",
    "residue_min_quantity_native",
    "residue_min_quantity_multiplier",
    "residue_min_notional",
    "residue_min_notional_currency",
)
# Fields that appear together or not at all.
STRATEGY_SIGNAL_FIELD_GROUPS: Final[tuple[tuple[str, ...], ...]] = (
    ("signal_id", "signal_event"),
    ("target_quantity", "target_quantity_native", "target_quantity_multiplier"),
    ("target_notional", "target_notional_currency"),
    (
        "reversal_close_quantity",
        "reversal_close_quantity_native",
        "reversal_close_quantity_multiplier",
        "reversal_closes_signal_id",
    ),
    ("arrival_price", "arrival_price_source", "arrival_observed_at"),
    ("residue_min_quantity", "residue_min_quantity_native", "residue_min_quantity_multiplier"),
    ("residue_min_notional", "residue_min_notional_currency"),
)
STRATEGY_SIGNAL_EVENTS: Final[tuple[str, ...]] = ("decided", "withdrawn", "closed")
STRATEGY_SIGNAL_ACTIONS: Final[tuple[str, ...]] = ("enter", "scale_in", "reduce", "exit")
STRATEGY_SIGNAL_CLOSED_REASONS: Final[tuple[str, ...]] = (
    "completed",
    "target_unreachable",
    "suppressed",
    "refused",
    "abandoned",
    "superseded",
)
STRATEGY_SIGNAL_ARRIVAL_SOURCES: Final[tuple[str, ...]] = ("quote_mid", "last_trade", "bar_close")
MAX_STRATEGY_SIGNAL_REASON_FIELDS: Final = 16
_REASON_FIELD_KEY: Final = re.compile(r"[a-z][a-z0-9_]{0,31}")
RUNNER_FACT_SIGNING_HEADER_FIELDS: Final[tuple[str, ...]] = (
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
)
REGISTRATION_SIGNING_DOMAIN: Final = "arx.runner_verification_key.register.v1"
PUBLICATION_SIGNING_DOMAIN: Final = "crucible.runner_capability.publish.v1"
RUNNER_FACT_EVENT_NAMESPACE: Final = UUID("834c6f30-4d2c-5f91-a2c4-5e8358fe6be4")
SUPPORTED_CURRENCIES: Final = frozenset(
    {"USD", "USDT", "USDC", "BTC", "ETH", "VUSDC", "VBTC", "VETH"}
)
MAX_FACTS_PER_BATCH: Final = 512
MAX_BATCH_BYTES: Final = 768 * 1024
MAX_VENUE_LEDGER_CHUNKS: Final = 4096
MAX_VENUE_LEDGER_ITEMS_PER_CHUNK: Final = 512
MAX_VENUE_LEDGER_CHUNK_BYTES: Final = 262_144
VENUE_LEDGER_SECTIONS: Final = ("balances", "positions", "fills", "fees", "cash_flows")
VENUE_LEDGER_COMPLETENESS_FIELDS: Final = (
    "balances_complete",
    "positions_complete",
    "fills_complete",
    "fees_complete",
    "cash_flows_complete",
)
VENUE_CASH_FLOW_KINDS: Final = frozenset(
    {
        "internal_transfer",
        "sub_account_transfer",
        "uid_transfer_out",
        "uid_transfer_in",
        "deposit",
        "withdrawal",
    }
)
# Which side of a cash flow is inside this account: the other side is either
# another user (identified by counterparty_uid) or the outside world.
_CASH_FLOW_ENDPOINTS: Final[Mapping[str, tuple[bool, bool]]] = MappingProxyType(
    {
        "internal_transfer": (True, True),
        "sub_account_transfer": (True, True),
        "uid_transfer_out": (True, False),
        "uid_transfer_in": (False, True),
        "deposit": (False, True),
        "withdrawal": (True, False),
    }
)
# The consumer's decimal type: a 96-bit integer mantissa and at most 28
# fractional digits.
_MAX_DECIMAL_MANTISSA: Final = 2**96 - 1
_MAX_DECIMAL_SCALE: Final = 28
_MAX_CASH_FLOW_ID_BYTES: Final = 256
# The consumer's identifier bounds, in UTF-8 bytes, by field.
_MAX_ORDER_LABEL_BYTES: Final = 64
_MAX_ASSET_BYTES: Final = 64
_MAX_VENUE_BYTES: Final = 128
_MAX_INSTRUMENT_BYTES: Final = 128
_MAX_FEE_KIND_BYTES: Final = 128
_MAX_PERIOD_BYTES: Final = 128
_MAX_VENUE_ID_BYTES: Final = 256
_MAX_WATERMARK_BYTES: Final = 512
_WALLET_TYPE_PATTERN: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")
_SUB_ACCOUNT_PATTERN: Final = re.compile(
    r"[^\s\x00-\x1f\x7f](?:[^\x00-\x1f\x7f]{0,126}[^\s\x00-\x1f\x7f])?"
)
RUNNER_STATE_SCHEMA_VERSION: Final = 1
OPENING_RELEASE_FACT_KIND: Final = "RunnerOpeningReleaseFact.v1"
RUNNER_FACT_KIND_PROJECTORS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "execution_fill": "reconciliation",
        "fill": "settlement",
        "position_closed": "settlement",
        "fee": "settlement",
        "period_closed": "settlement",
        "equity_snapshot": "risk",
        OPENING_RELEASE_FACT_KIND: "risk",
        "position_snapshot": "risk",
        "heartbeat": "health",
        "RunnerRuntimeLogFact.v1": "health",
        "venue_ledger_snapshot_manifest": "reconciliation",
        "venue_ledger_snapshot_chunk": "reconciliation",
        "reconciliation_period_closed": "reconciliation",
        "RunnerValuationCheckpointFact.v1": "reconciliation",
        "RunnerDeploymentLifecycleFact.v1": "deployment_lifecycle",
        "RunnerInstanceTerminalValuationFact.v1": "settlement",
        "RunnerOrderEventFact.v1": "reconciliation",
        "RunnerFillCorrectionFact.v1": "settlement",
    }
)
RUNNER_FACT_PROJECTOR_CONTRACTS: Final[Mapping[str, Mapping[str, object]]] = MappingProxyType(
    {
        "risk": MappingProxyType(
            {
                "schema_version": 1,
                "equity_snapshot": "v1",
                "opening_release": "v1",
                "opening_inventory": {
                    "schema_revision": 1,
                    "source_models": [
                        "unavailable",
                        "sodex_public_account_v1",
                        "binance-usdm-single-asset-one-way-v1",
                    ],
                    "capture_apis": ["sodex_public_get_v1", "binance-usdm-rest-bracket-v1"],
                    "mapping_revisions": ["binance_usdm_asset_codes_v1"],
                    # Engine wheels of the native models. A Binance observation is
                    # compared with the image of the manifest's own runtime instead.
                    "runtime_artifact_digests": [],
                    "complete_models": ["binance-usdm-single-asset-one-way-v1"],
                },
                "position_snapshot": "v1",
                "heartbeat": "v1",
            }
        ),
        "settlement": MappingProxyType(
            {
                "schema_version": 1,
                "fill": "v1",
                "position_closed": "v1",
                "fee": "v1",
                "period_closed": "v1",
                "terminal_valuation": "v1",
                "fill_correction": "v1",
            }
        ),
        "reconciliation": MappingProxyType(
            {
                "schema_version": 1,
                "execution_fill": "v1",
                "venue_ledger_snapshot_manifest": "v1",
                "venue_ledger_snapshot_chunk": "v1",
                "reconciliation_period_closed": "v1",
                "valuation_checkpoint": "v1",
                "order_lineage": "v1",
            }
        ),
        "health": MappingProxyType(
            {
                "schema_version": 1,
                "heartbeat": "v1",
            }
        ),
        "deployment_lifecycle": MappingProxyType(
            {
                "schema_version": 1,
                "deployment_lifecycle": "v1",
            }
        ),
    }
)
TERMINAL_VALUATION_KIND: Final = "RunnerInstanceTerminalValuationFact.v1"
ORDER_EVENT_KIND: Final = "RunnerOrderEventFact.v1"
FILL_CORRECTION_KIND: Final = "RunnerFillCorrectionFact.v1"
ORDER_EVENTS: Final[tuple[str, ...]] = (
    "initialized",
    "submitted",
    "updated",
    "rejected",
    "denied",
    "refused",
    "canceled",
    "expired",
    "modify_refused",
    "modify_rejected",
    "cancel_rejected",
    "fill_voided",
)
ORDER_PURPOSES: Final[tuple[str, ...]] = (
    "entry",
    "scale_in",
    "exit",
    "reduce",
    "protective_stop",
    "take_profit",
    "flatten",
    "unspecified",
)
ORDER_EXECUTION_RELATIONS: Final[tuple[str, ...]] = ("original", "exec_slice", "retry", "replace")
ORDER_ATTRIBUTION_SOURCES: Final[tuple[str, ...]] = ("order_tag", "derived", "none")
ORDER_UNATTRIBUTED_REASONS: Final[tuple[str, ...]] = (
    "runner_shutdown_flatten",
    "runner_breaker_flatten",
    "recovered_without_attribution",
    "strategy_without_signal_hook",
    "missing_signal_tag",
    "legacy_without_signal",
    "reserved_tag_forged",
    "signal_rate_limited",
)
# The engine's order types, by their enum names in lower case.
ORDER_TYPES: Final[tuple[str, ...]] = (
    "market",
    "limit",
    "stop_market",
    "stop_limit",
    "market_to_limit",
    "market_if_touched",
    "limit_if_touched",
    "trailing_stop_market",
    "trailing_stop_limit",
)
ORDER_TIME_IN_FORCE: Final[tuple[str, ...]] = (
    "gtc",
    "ioc",
    "fok",
    "gtd",
    "day",
    "at_the_open",
    "at_the_close",
)
ORDER_CONTINGENCY_TYPES: Final[tuple[str, ...]] = ("oco", "oto", "ouo")
# The coarse order state a voided fill leaves; an engine void never ends in filled.
ORDER_STATUS_AFTER_VOID: Final[tuple[str, ...]] = (
    "working",
    "partially_filled",
    "canceled",
    "expired",
    "voided",
)
# Which prices an order carries, by type: (limit, trigger) when the order is
# created, then (limit, trigger) an update may carry. Each entry is "required",
# "optional" or "absent". An update does not name its type, so only the creation
# columns can be checked on one fact; the update columns are checked against the
# order's initialized fact.
ORDER_PRICE_RULES: Final[Mapping[str, tuple[str, str, str, str]]] = MappingProxyType(
    {
        "market": ("absent", "absent", "absent", "absent"),
        "market_to_limit": ("absent", "absent", "optional", "absent"),
        "limit": ("required", "absent", "optional", "absent"),
        "stop_market": ("absent", "required", "absent", "optional"),
        "market_if_touched": ("absent", "required", "absent", "optional"),
        "stop_limit": ("required", "required", "optional", "optional"),
        "limit_if_touched": ("required", "required", "optional", "optional"),
        "trailing_stop_market": ("absent", "optional", "absent", "optional"),
        "trailing_stop_limit": ("optional", "optional", "optional", "optional"),
    }
)
# Purposes a derived signal never covers: these orders predate decision signals.
_PROTECTIVE_ORDER_PURPOSES: Final = frozenset({"protective_stop", "take_profit"})
_REASON_CODE: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")
_WIRE_UUID: Final = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
)
_ORDER_ELEMENTS: Final = frozenset(
    {"instrument", "side", "order_type", "time_in_force", "reduce_only"}
)
_ORDER_ATTRIBUTION: Final = frozenset({"order_purpose", "execution_relation", "attribution_source"})
_ORDER_ATTRIBUTION_LINKS: Final = frozenset(
    {"signal_id", "unattributed_reason", "derived_signal_fact_id"}
)
_ORDER_RELATIONS: Final = frozenset(
    {
        "closes_signal_id",
        "parent_client_order_id",
        "retry_of_client_order_id",
        "replaces_client_order_id",
    }
)
_ORDER_ENGINE_RECORDS: Final = frozenset(
    {"exec_spawn_id", "order_list_id", "venue_parent_order_id", "contingency_type"}
)
_ORDER_PRICES: Final = frozenset({"limit_price", "trigger_price"})
_ORDER_REQUESTED: Final = frozenset(
    {"requested_quantity", "requested_limit_price", "requested_trigger_price"}
)
_ORDER_VOID: Final = frozenset(
    {
        "voided_venue_trade_id",
        "correction_id",
        "voided_quantity",
        "is_reopened",
        "from_reconciliation",
        "order_status_after",
        "leaves_quantity_after",
    }
)
_VOID_COMMISSION: Final = frozenset(
    {
        "commission_voided",
        "commission_voided_currency",
        "fill_commission",
        "fill_commission_currency",
    }
)
_ORDER_CREATION_REQUIRED: Final = (
    _ORDER_ELEMENTS | _ORDER_ATTRIBUTION | {"quantity", "quantity_multiplier"}
)
_ORDER_CREATION_OPTIONAL: Final = (
    _ORDER_ATTRIBUTION_LINKS | _ORDER_RELATIONS | _ORDER_ENGINE_RECORDS | _ORDER_PRICES
)
# The caller's fields each order event takes, as (required, optional). The
# optional set also holds fields a rule below makes required for some inputs.
ORDER_EVENT_FIELDS: Final[Mapping[str, tuple[frozenset[str], frozenset[str]]]] = MappingProxyType(
    {
        "initialized": (_ORDER_CREATION_REQUIRED, _ORDER_CREATION_OPTIONAL),
        "refused": (_ORDER_CREATION_REQUIRED | {"reason_code"}, _ORDER_CREATION_OPTIONAL),
        "submitted": (frozenset(), frozenset()),
        "updated": (frozenset({"quantity", "quantity_multiplier"}), _ORDER_PRICES),
        "rejected": (frozenset({"reason_code"}), frozenset()),
        "denied": (frozenset({"reason_code"}), frozenset()),
        "canceled": (frozenset(), frozenset({"last_trigger_price"})),
        "expired": (frozenset(), frozenset({"last_trigger_price"})),
        "modify_refused": (
            frozenset({"requested_values_known", "reason_code"}),
            _ORDER_REQUESTED | {"quantity_multiplier"},
        ),
        "modify_rejected": (
            frozenset({"requested_values_known", "reason_code"}),
            _ORDER_REQUESTED | {"quantity_multiplier"},
        ),
        "cancel_rejected": (frozenset({"reason_code"}), frozenset()),
        "fill_voided": (
            _ORDER_VOID | {"instrument", "quantity_multiplier"},
            _VOID_COMMISSION,
        ),
    }
)


def _capability_shape(
    *,
    terminal_valuation: bool,
    valuation_checkpoint: bool,
    order_lineage: bool,
    fill_correction: bool,
    opening_release: bool = False,
) -> tuple[dict[str, str], dict[str, dict[str, object]]]:
    projectors = dict(RUNNER_FACT_KIND_PROJECTORS)
    contracts = {
        projector: deepcopy(dict(contract))
        for projector, contract in RUNNER_FACT_PROJECTOR_CONTRACTS.items()
    }
    for declared, kind, projector, flag in (
        (terminal_valuation, TERMINAL_VALUATION_KIND, "settlement", "terminal_valuation"),
        (
            valuation_checkpoint,
            "RunnerValuationCheckpointFact.v1",
            "reconciliation",
            "valuation_checkpoint",
        ),
        (order_lineage, ORDER_EVENT_KIND, "reconciliation", "order_lineage"),
        (fill_correction, FILL_CORRECTION_KIND, "settlement", "fill_correction"),
        (opening_release, OPENING_RELEASE_FACT_KIND, "risk", "opening_release"),
    ):
        if not declared:
            projectors.pop(kind)
            contracts[projector].pop(flag)
    return projectors, contracts


def runner_fact_capability_shape(
    *,
    order_lineage: bool = False,
    fill_correction: bool = False,
    opening_release: bool = False,
) -> tuple[dict[str, str], dict[str, dict[str, object]]]:
    """The projectors and contracts of a capability on the current shape, with
    optional lineage, correction and opening-decision flags as asked."""

    return _capability_shape(
        terminal_valuation=True,
        valuation_checkpoint=True,
        order_lineage=order_lineage,
        fill_correction=fill_correction,
        opening_release=opening_release,
    )


# Each optional flag is declared exactly when its kind is routed, so old
# receipts remain valid. Lineage, correction and opening decisions require the
# current terminal/checkpoint shape.
RUNNER_FACT_CAPABILITY_SHAPES: Final[
    tuple[tuple[dict[str, str], dict[str, dict[str, object]]], ...]
] = (
    _capability_shape(
        terminal_valuation=True,
        valuation_checkpoint=True,
        order_lineage=False,
        fill_correction=False,
    ),
    _capability_shape(
        terminal_valuation=False,
        valuation_checkpoint=True,
        order_lineage=False,
        fill_correction=False,
    ),
    _capability_shape(
        terminal_valuation=False,
        valuation_checkpoint=False,
        order_lineage=False,
        fill_correction=False,
    ),
    _capability_shape(
        terminal_valuation=True,
        valuation_checkpoint=True,
        order_lineage=True,
        fill_correction=False,
    ),
    _capability_shape(
        terminal_valuation=True,
        valuation_checkpoint=True,
        order_lineage=False,
        fill_correction=True,
    ),
    _capability_shape(
        terminal_valuation=True, valuation_checkpoint=True, order_lineage=True, fill_correction=True
    ),
    *(
        _capability_shape(
            terminal_valuation=True,
            valuation_checkpoint=True,
            order_lineage=lineage,
            fill_correction=correction,
            opening_release=True,
        )
        for lineage in (False, True)
        for correction in (False, True)
    ),
)
# Actual fixed-wheel qualification is recorded in native-census-qualification.md.
# The default capability remains unchanged; only this exact tuple may be declared.
QUALIFIED_NATIVE_CENSUS_INVENTORY: Final[Mapping[str, object]] = {
    "schema_revision": 1,
    "source_models": ["sandbox-account-state-v1", "sodex_public_account_v1", "unavailable"],
    "capture_apis": ["execution-account-capture-v1", "sodex_public_get_v1"],
    "mapping_revisions": ["native_currency_codes_v1"],
    "runtime_artifact_digests": [
        "e7cbea544961fdc23d51486d5fad954bd5974cbc8d543628323d9a3c7dbd195e"
    ],
    "complete_models": ["sandbox-account-state-v1"],
}
QUALIFIED_PAPERTRADE_CASH_INVENTORY: Final[Mapping[str, object]] = {
    "schema_revision": 1,
    "source_models": ["unavailable", "sodex_public_account_v1", "papertrade-account-state-v1"],
    "capture_apis": ["sodex_public_get_v1", "papertrade-account-observation-v1"],
    "mapping_revisions": ["papertrade_usdc_raw18_v1"],
    "complete_models": ["papertrade-account-state-v1"],
}


def declared_runtime_image_digest(manifest: Mapping[str, Any]) -> str | None:
    """The image a capability declares as its runtime, in lowercase hexadecimal.

    The deployment states this digest and the runner compares the declaration with its
    own at startup; the image cannot measure itself. A development runtime has none.
    """

    runtime = manifest.get("runtime")
    if not isinstance(runtime, Mapping) or runtime.get("distribution") != "oci_image":
        return None
    image = runtime.get("image_digest")
    if not isinstance(image, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", image) is None:
        return None
    return image.removeprefix("sha256:")


def _known_qualified_opening_contract(manifest: Mapping[str, Any]) -> bool:
    runtime = manifest.get("runtime")
    if not isinstance(runtime, dict):
        return False
    version = runtime.get("engine_version")
    if version == "2.0.0rc5+papertrade.7":
        qualified, release, route = QUALIFIED_NATIVE_CENSUS_INVENTORY, None, None
    elif isinstance(version, str) and version in PAPERTRADE_HOLD_RUNTIME_DIGESTS:
        qualified = {
            **QUALIFIED_PAPERTRADE_CASH_INVENTORY,
            "runtime_artifact_digests": [PAPERTRADE_HOLD_RUNTIME_DIGESTS[version]],
        }
        release, route = "v1", "risk"
    else:
        return False

    contracts = deepcopy(manifest.get("runner_fact_contracts"))
    projectors = manifest.get("fact_kind_projectors")
    if not isinstance(contracts, dict) or not isinstance(projectors, dict):
        return False
    risk = contracts.get("risk")
    if (
        not isinstance(risk, dict)
        or risk.get("opening_inventory") != qualified
        or type(risk["opening_inventory"]["schema_revision"]) is not int
        or risk.get("opening_release") != release
        or projectors.get(OPENING_RELEASE_FACT_KIND) != route
    ):
        return False
    risk["opening_inventory"] = deepcopy(
        RUNNER_FACT_PROJECTOR_CONTRACTS["risk"]["opening_inventory"]
    )
    return (projectors, contracts) in RUNNER_FACT_CAPABILITY_SHAPES


# A terminal valuation is only "same boundary" when its prices and the stop it
# values are this close to the moment the portfolio was read.
MAX_TERMINAL_VALUATION_GAP_SECONDS: Final = 60
# Ordered by precedence: when several hold, the first one is the reason, so the
# fact bytes and the consumer's rejection text are both unique.
TERMINAL_VALUATION_REASON_CODES: Final[tuple[str, ...]] = (
    "no_prior_running_generation",
    "engine_not_running_at_stop",
    "process_exit_before_confirmation",
    "stop_timeout",
    "engine_task_failed",
    "capture_persist_failed",
    "valuation_unavailable",
    "no_prior_signed_equity",
    "valuation_unreliable",
    "state_changed_after_valuation",
    "valuation_gap_exceeded",
    "valuation_out_of_contract",
)
_TERMINAL_ACCOUNT_SCOPE_FIELDS: Final = frozenset(
    {"venue", "credential_scope_id", "credential_scope_digest", "sub_account", "wallet_type"}
)
_TERMINAL_PRIOR_EQUITY_FIELDS: Final = frozenset(
    {"event_id", "seq", "amount", "currency", "observed_at"}
)
_TERMINAL_POSITION_FIELDS: Final = frozenset({"instrument", "quantity", "mark_price", "currency"})
_TERMINAL_VALUATION_FIELDS: Final = frozenset(
    {
        "kind",
        "event_id",
        "tenant_id",
        "mode",
        "runner_id",
        "deployment_instance_id",
        "deployment_spec_id",
        "deployment_spec_digest",
        "generation",
        "issuer_key_id",
        "command_fingerprint",
        "closes_generation",
        "outcome",
        "reason_code",
        "account_scope",
        "valuation_source",
        "position_policy",
        "period",
        "stop_requested_at",
        "valuation_observed_at",
        "marks_oldest_at",
        "stop_effective_at",
        "equity",
        "open_positions",
        "prior_equity",
        "valuation_digest",
    }
)
_NATS_TOKEN = re.compile(r"^[A-Za-z0-9_-]+$")
_LOWER_HEX_64 = re.compile(r"^[0-9a-f]{64}$")
_log = get_logger("custos.runner_fact")


class RunnerFactError(RuntimeError):
    """Base error for RunnerFact production."""


class RunnerFactContractError(RunnerFactError):
    """A fact or authority value violates the wire contract."""


def validate_runner_fact_payload(value: object, *, path: str = "$") -> None:
    """Reject values whose canonical JSON representation is language-dependent."""

    if isinstance(value, float):
        raise RunnerFactContractError(
            f"runner fact payload {path} must not contain Python float; "
            "use int or a canonical decimal string"
        )
    if isinstance(value, Mapping):
        for key, item in value.items():
            validate_runner_fact_payload(item, path=f"{path}.{key}")
        return
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            validate_runner_fact_payload(item, path=f"{path}[{index}]")


class RunnerFactPayloadTooLarge(RunnerFactContractError):
    """A canonical batch cannot fit the transport's byte budget."""


class RunnerFactIdentityError(RunnerFactError):
    """The local signing identity is absent, unsafe, or corrupt."""


class RunnerStateMigrationError(RunnerFactError):
    """The single SQLite state schema cannot be safely opened or migrated."""


class RunnerStateAuthorityError(RunnerFactError):
    """A durable instance is being addressed through a different authority."""


class OpeningGateGenerationDiffers(RunnerStateAuthorityError):
    """The opening gate and desired command now name another generation or identity.

    The order gate is the one caller that looks further: a node whose own command was
    replaced by a later one for the same deployment spec may still cancel and reduce
    until that command takes effect. Every other caller treats this as the refusal it
    always was."""


class RunnerOpeningReleaseAwaitingAcknowledgement(RunnerStateAuthorityError):
    """The account matches the command and must remain closed pending acknowledgement."""


class RunnerPostTradeRiskBreach(RunnerStateAuthorityError):
    """An authoritative fill was persisted and latched after breaching policy."""


class RunnerStateDurabilityError(RunnerFactError):
    """A command state transition cannot satisfy the single-store invariant."""


class RunnerStateSupersededError(RunnerStateDurabilityError):
    """A newer durable command has replaced the one being applied."""


@dataclass(frozen=True, slots=True)
class FillCapReading:
    """What a cap is compared with now, and the cap in force."""

    notional: Decimal
    limit: Decimal


@dataclass(frozen=True, slots=True)
class RunnerFillCapLatch:
    """What fills over a cap latched: the caps still over, or the last one that was."""

    latched_at_ns: int
    cleared_at_ns: int | None
    order: FillCapReading | None
    total: FillCapReading | None


@dataclass(frozen=True, slots=True)
class RememberedClose:
    """An engine reduction whose opening order cannot be matched after recovery."""

    client_order_id: str
    instrument_id: str | None
    side: str | None


@dataclass(frozen=True, slots=True)
class OrderReservationSnapshot:
    deployment_instance_id: UUID
    client_order_id: str
    policy_id: UUID
    reserved_notional: Decimal
    filled_exposure: Decimal
    filled_quantity: Decimal
    state: str


@dataclass(frozen=True, slots=True)
class OrderReservationRebuildEntry:
    deployment_instance_id: UUID
    client_order_id: str
    reserved_notional: Decimal


@dataclass(frozen=True, slots=True)
class RunnerExposureSnapshot:
    policy_id: UUID
    open_exposure: Decimal
    reserved_notional: Decimal
    total_exposure: Decimal
    max_total_notional: Decimal
    within_policy: bool
    source_digest: str | None


def _canonical_json_bytes(value: Any) -> bytes:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise RunnerFactContractError(f"value is not canonical JSON: {exc}") from exc


def _sha256_hex(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def runner_fact_signing_header(value: Mapping[str, Any]) -> dict[str, Any]:
    """Return the exact ordered and closed RunnerFact v1 signing header."""

    if not isinstance(value, Mapping):
        raise RunnerFactContractError("RunnerFact signing input must be an object")
    header_keys = frozenset(RUNNER_FACT_SIGNING_HEADER_FIELDS)
    input_keys = frozenset(value)
    batch_keys = header_keys | {"facts", "signature"}
    if input_keys not in {header_keys, batch_keys}:
        raise RunnerFactContractError("RunnerFact signing header fields differ from v1 contract")
    header = {field: value[field] for field in RUNNER_FACT_SIGNING_HEADER_FIELDS}
    if input_keys == batch_keys:
        facts = value["facts"]
        validate_runner_fact_payload(facts, path="$.facts")
        if header["payload_digest"] != _sha256_hex(_canonical_json_bytes(facts)):
            raise RunnerFactContractError("RunnerFact signing payload digest differs from facts")
    return header


def runner_fact_signing_preimage(value: Mapping[str, Any]) -> bytes:
    """Build DOMAIN plus canonical JSON header bytes for RunnerFact v1."""

    return RUNNER_FACT_SIGNING_DOMAIN + _canonical_json_bytes(runner_fact_signing_header(value))


def strategy_signal_signing_payload(value: Mapping[str, Any]) -> dict[str, Any]:
    """Return the exact closed payload signed by StrategySignalFact.v1.

    Every field of ``RUNNER_STRATEGY_SIGNAL_SIGNING_FIELDS`` is present; a decision
    field is present only with a value and only in a combination the contract
    allows. A decision field written as null is refused: absent and null would
    sign different bytes for the same signal.
    """

    if not isinstance(value, Mapping):
        raise RunnerFactContractError("strategy signal signing input must be an object")
    required = frozenset(RUNNER_STRATEGY_SIGNAL_SIGNING_FIELDS)
    input_keys = frozenset(value) - {"signature"}
    if not required <= input_keys <= required | frozenset(RUNNER_STRATEGY_SIGNAL_DECISION_FIELDS):
        raise RunnerFactContractError("strategy signal signing fields differ from v1 contract")
    decision = {
        field: value[field] for field in RUNNER_STRATEGY_SIGNAL_DECISION_FIELDS if field in value
    }
    _require_signal_decision_shape(decision)
    return {
        **{field: value[field] for field in RUNNER_STRATEGY_SIGNAL_SIGNING_FIELDS},
        **decision,
    }


def _require_signal_decision_shape(decision: Mapping[str, Any]) -> None:
    """Which decision fields may appear together, whatever their values."""

    if any(value is None for value in decision.values()):
        raise RunnerFactContractError("a strategy signal decision field is absent, never null")
    for group in STRATEGY_SIGNAL_FIELD_GROUPS:
        present = [field for field in group if field in decision]
        if present and len(present) != len(group):
            raise RunnerFactContractError(f"{', '.join(group)} appear together")
    if not decision:
        return
    if "signal_id" not in decision:
        raise RunnerFactContractError("a strategy signal decision needs signal_id")
    event = decision["signal_event"]
    rest = set(decision) - {"signal_id", "signal_event"}
    if event == "withdrawn":
        allowed: set[str] = set()
    elif event == "closed":
        allowed = {"closed_reason"}
        if "closed_reason" not in decision:
            raise RunnerFactContractError("a closed signal names its closed_reason")
    elif event == "decided":
        allowed = set(RUNNER_STRATEGY_SIGNAL_DECISION_FIELDS) - {
            "signal_id",
            "signal_event",
            "closed_reason",
        }
        if "signal_action" not in decision:
            raise RunnerFactContractError("a decided signal names its signal_action")
        if ("target_quantity" in decision) == ("target_notional" in decision):
            raise RunnerFactContractError(
                "a decided signal targets a quantity or a notional, exactly one"
            )
    else:
        raise RunnerFactContractError("signal_event must be decided, withdrawn or closed")
    if rest - allowed:
        raise RunnerFactContractError(
            f"a {event} signal does not carry {', '.join(sorted(rest - allowed))}"
        )


def _signal_decision(decision: Mapping[str, Any]) -> dict[str, Any]:
    """Normalise the decision a caller gives: native quantities with their
    multiplier in, exact base-asset quantities out."""

    given = {name: value for name, value in decision.items() if value is not None}
    for base in ("target_quantity", "reversal_close_quantity", "residue_min_quantity"):
        if base in given:
            raise RunnerFactContractError(f"{base} is computed from its native quantity")
    accepted = set(RUNNER_STRATEGY_SIGNAL_DECISION_FIELDS) - {
        "target_quantity",
        "reversal_close_quantity",
        "residue_min_quantity",
    }
    unknown = set(given) - accepted
    if unknown:
        raise RunnerFactContractError(f"not strategy signal fields: {', '.join(sorted(unknown))}")
    result: dict[str, Any] = {}
    for name, value in given.items():
        if name in {"signal_id", "reversal_closes_signal_id", "supersedes_signal_id"}:
            result[name] = _wire_uuid(value, name)
        elif name == "signal_event":
            result[name] = _enum(value, STRATEGY_SIGNAL_EVENTS, name)
        elif name == "signal_action":
            result[name] = _enum(value, STRATEGY_SIGNAL_ACTIONS, name)
        elif name == "closed_reason":
            result[name] = _enum(value, STRATEGY_SIGNAL_CLOSED_REASONS, name)
        elif name == "arrival_price_source":
            result[name] = _enum(value, STRATEGY_SIGNAL_ARRIVAL_SOURCES, name)
        elif name in {"target_notional_currency", "residue_min_notional_currency"}:
            result[name] = _currency(value)
        elif name in {"arrival_observed_at", "valid_until"}:
            result[name] = _timestamp(value, name)
        elif name == "reason_code":
            result[name] = _reason_code(value)
        elif name == "reason_fields":
            result[name] = _reason_fields(value)
        else:
            result[name] = _positive_quantity(value, name)
    for base in ("target_quantity", "reversal_close_quantity", "residue_min_quantity"):
        native, multiplier = f"{base}_native", f"{base}_multiplier"
        if native in result and multiplier in result:
            result[base] = _base_quantity(result[native], result[multiplier], base)
    _require_signal_decision_shape(result)
    return result


def _reason_fields(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping) or len(value) > MAX_STRATEGY_SIGNAL_REASON_FIELDS:
        raise RunnerFactContractError(
            f"reason_fields holds at most {MAX_STRATEGY_SIGNAL_REASON_FIELDS} numeric fields"
        )
    fields: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not _REASON_FIELD_KEY.fullmatch(key):
            raise RunnerFactContractError("a reason_fields key is a short lower-case code")
        if isinstance(item, bool) or not isinstance(item, (str, int, Decimal)):
            raise RunnerFactContractError("a reason_fields value is a decimal")
        fields[key] = _signed_decimal(item, f"reason_fields.{key}", bounded=True)
    return fields


def _utc_now() -> str:
    return render_utc(datetime.now(UTC))


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


def _uuid(value: UUID | str, field: str) -> str:
    try:
        parsed = value if isinstance(value, UUID) else UUID(str(value))
    except (TypeError, ValueError, AttributeError) as exc:
        raise RunnerFactContractError(f"{field} must be a UUID") from exc
    if parsed.int == 0:
        raise RunnerFactContractError(f"{field} must not be nil")
    return str(parsed)


def _non_empty(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RunnerFactContractError(f"{field} must be a non-empty string")
    return value.strip()


def _identifier(value: Any, field: str, max_bytes: int) -> str:
    """An identifier the consumer accepts: non-blank, at most ``max_bytes`` UTF-8
    bytes, and free of Unicode control characters (category Cc)."""

    text = _non_empty(value, field)
    if len(text.encode("utf-8")) > max_bytes or any(
        unicodedata.category(character) == "Cc" for character in text
    ):
        raise RunnerFactContractError(
            f"{field} must be at most {max_bytes} UTF-8 bytes without control characters"
        )
    return text


def _settlement_period(value: Any) -> str:
    period = _non_empty(value, "period")
    try:
        parsed = datetime.strptime(period, "%Y-%m")
    except ValueError as error:
        raise RunnerFactContractError("settlement period must use YYYY-MM") from error
    if parsed.strftime("%Y-%m") != period:
        raise RunnerFactContractError("settlement period must use YYYY-MM")
    return period


def _decimal(
    value: Decimal | str | int, field: str, *, positive: bool = False, bounded: bool = False
) -> str:
    if isinstance(value, float):
        raise RunnerFactContractError(f"{field} must not be a binary float")
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise RunnerFactContractError(f"{field} must be a decimal") from exc
    if not parsed.is_finite():
        raise RunnerFactContractError(f"{field} must be finite")
    if positive and parsed <= 0:
        raise RunnerFactContractError(f"{field} must be greater than zero")
    if not positive and parsed < 0:
        raise RunnerFactContractError(f"{field} must not be negative")
    return _render_decimal(parsed, field, bounded=bounded)


def _render_decimal(parsed: Decimal, field: str, *, bounded: bool) -> str:
    """Render a finite decimal; zero is written without a sign.

    With ``bounded`` the value must also fit the consumer's decimal type, a
    96-bit integer mantissa with at most 28 fractional digits, so it is
    refused here rather than signed and rejected downstream. Every wire field
    is bounded. Off the wire the runner keeps exact arithmetic: a conversion
    rate divides (1 / 60000 has 32 fractional digits), so a value derived from
    one is refused when it reaches a fact rather than rounded.
    """
    if parsed.is_zero():
        return "0"
    if not bounded:
        return _plain_decimal(parsed)
    # Integer arithmetic only: Decimal.normalize() rounds to the context
    # precision and would misjudge a 29-digit mantissa.
    _, digits, exponent = parsed.as_tuple()
    assert isinstance(exponent, int)
    mantissa = int("".join(map(str, digits)))
    while exponent < 0 and mantissa % 10 == 0:
        mantissa //= 10
        exponent += 1
    if exponent > 0:
        mantissa *= 10**exponent
    if -min(exponent, 0) > _MAX_DECIMAL_SCALE or mantissa > _MAX_DECIMAL_MANTISSA:
        raise RunnerFactContractError(f"{field} is outside the representable decimal range")
    return _plain_decimal(parsed)


def _plain_decimal(parsed: Decimal) -> str:
    rendered = format(parsed, "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return rendered


def _signed_decimal(value: Decimal | str | int, field: str, *, bounded: bool = False) -> str:
    if isinstance(value, float):
        raise RunnerFactContractError(f"{field} must not be a binary float")
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise RunnerFactContractError(f"{field} must be a decimal") from exc
    if not parsed.is_finite():
        raise RunnerFactContractError(f"{field} must be finite")
    return _render_decimal(parsed, field, bounded=bounded)


def _timestamp(value: datetime | str, field: str) -> str:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise RunnerFactContractError(f"{field} must include a timezone")
        return render_utc(value)
    text = _non_empty(value, field)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise RunnerFactContractError(f"{field} must be RFC3339") from exc
    if parsed.tzinfo is None:
        raise RunnerFactContractError(f"{field} must include a timezone")
    return render_utc(parsed)


def _currency(value: str) -> str:
    """Return the exact v1 Currency wire; object compatibility is forbidden."""
    currency = _non_empty(value, "currency")
    if currency != currency.upper() or currency not in SUPPORTED_CURRENCIES:
        raise RunnerFactContractError("currency is outside the supported asset codes")
    return currency


def _side(value: str) -> str:
    normalized = value.lower().strip()
    if normalized not in {"buy", "sell"}:
        raise RunnerFactContractError("side must be buy or sell")
    return normalized


@dataclass(frozen=True, slots=True)
class RunnerFactAuthority:
    tenant_id: str
    trading_mode: str
    runner_id: UUID
    deployment_instance_id: UUID
    deployment_spec_id: UUID
    deployment_spec_digest: str
    generation: int
    strategy_id: UUID
    capability_version_id: UUID
    capability_version: int
    capability_manifest_digest: str

    def __post_init__(self) -> None:
        _non_empty(self.tenant_id, "tenant_id")
        if not _NATS_TOKEN.fullmatch(self.tenant_id) or len(self.tenant_id) > 64:
            raise RunnerFactContractError(
                "tenant_id must be one ASCII subject token of 1..64 bytes"
            )
        if self.trading_mode not in {"live", "sandbox", "testnet"}:
            raise RunnerFactContractError("trading_mode must be live, sandbox, or testnet")
        _uuid(self.runner_id, "runner_id")
        _uuid(self.deployment_instance_id, "deployment_instance_id")
        _uuid(self.deployment_spec_id, "deployment_spec_id")
        if type(self.generation) is not int or self.generation < 1:
            raise RunnerFactContractError("generation must be a positive integer")
        _uuid(self.strategy_id, "strategy_id")
        _uuid(self.capability_version_id, "capability_version_id")
        if self.capability_version < 1:
            raise RunnerFactContractError("capability_version must be positive")
        if not _LOWER_HEX_64.fullmatch(self.capability_manifest_digest):
            raise RunnerFactContractError(
                "capability_manifest_digest must be 64 lowercase hexadecimal characters"
            )
        if not _LOWER_HEX_64.fullmatch(self.deployment_spec_digest):
            raise RunnerFactContractError(
                "deployment_spec_digest must be 64 lowercase hexadecimal characters"
            )

    @property
    def stream_key(self) -> str:
        return (
            f"{self.tenant_id}:{self.trading_mode}:{self.runner_id}:{self.deployment_instance_id}"
        )

    @property
    def subject(self) -> str:
        return f"crucible.runner.fact.v1.{self.tenant_id}.{self.runner_id}.{self.trading_mode}"


def _authority_document(authority: RunnerFactAuthority) -> dict[str, Any]:
    return {
        "tenant_id": authority.tenant_id,
        "trading_mode": authority.trading_mode,
        "runner_id": str(authority.runner_id),
        "deployment_instance_id": str(authority.deployment_instance_id),
        "deployment_spec_id": str(authority.deployment_spec_id),
        "deployment_spec_digest": authority.deployment_spec_digest,
        "generation": authority.generation,
        "strategy_id": str(authority.strategy_id),
        "capability_version_id": str(authority.capability_version_id),
        "capability_version": authority.capability_version,
        "capability_manifest_digest": authority.capability_manifest_digest,
    }


def _authority_from_document(value: Mapping[str, Any]) -> RunnerFactAuthority:
    return RunnerFactAuthority(
        tenant_id=str(value["tenant_id"]),
        trading_mode=str(value["trading_mode"]),
        runner_id=UUID(str(value["runner_id"])),
        deployment_instance_id=UUID(str(value["deployment_instance_id"])),
        deployment_spec_id=UUID(str(value["deployment_spec_id"])),
        deployment_spec_digest=str(value["deployment_spec_digest"]),
        generation=int(value["generation"]),
        strategy_id=UUID(str(value["strategy_id"])),
        capability_version_id=UUID(str(value["capability_version_id"])),
        capability_version=int(value["capability_version"]),
        capability_manifest_digest=str(value["capability_manifest_digest"]),
    )


@dataclass(frozen=True, slots=True)
class RunnerFactRegistrationRequest:
    idempotency_key: UUID
    body: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class RunnerCapabilityPublicationRequest:
    idempotency_key: UUID
    capability_version_id: UUID
    capability_version: int
    manifest_digest: str
    body: Mapping[str, Any]


class RunnerFactIdentity:
    """An Ed25519 signer loaded only from the encrypted machine vault."""

    def __init__(self, private_key: Ed25519PrivateKey, key_id: str) -> None:
        self._private_key = private_key
        self.key_id = _non_empty(key_id, "key_id")

    @classmethod
    def from_private_bytes(cls, private_bytes: bytes, key_id: str) -> RunnerFactIdentity:
        if len(private_bytes) != 32:
            raise RunnerFactIdentityError("Ed25519 private key must contain 32 bytes")
        private_key = Ed25519PrivateKey.from_private_bytes(private_bytes)
        public_digest = _sha256_hex(
            private_key.public_key().public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            )
        )
        expected_key_id = f"ed25519-{public_digest[:32]}"
        if key_id != expected_key_id:
            raise RunnerFactIdentityError("machine key id does not match Ed25519 private key")
        return cls(private_key, key_id)

    @property
    def public_key_bytes(self) -> bytes:
        return self._private_key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )

    def sign_batch_payload(self, canonical_payload: bytes) -> str:
        signature = self._private_key.sign(RUNNER_FACT_SIGNING_DOMAIN + canonical_payload)
        return base64.urlsafe_b64encode(signature).rstrip(b"=").decode("ascii")

    def sign_strategy_signal_payload(self, canonical_payload: bytes) -> str:
        signature = self._private_key.sign(
            RUNNER_STRATEGY_SIGNAL_SIGNING_DOMAIN + canonical_payload
        )
        return base64.urlsafe_b64encode(signature).rstrip(b"=").decode("ascii")

    def registration_request(
        self,
        *,
        tenant_id: str,
        runner_id: UUID,
        capability_version_id: UUID,
        capability_version: int,
        manifest_digest: str,
        idempotency_key: UUID | None = None,
    ) -> RunnerFactRegistrationRequest:
        tenant = _non_empty(tenant_id, "tenant_id")
        runner = _uuid(runner_id, "runner_id")
        capability_id = _uuid(capability_version_id, "capability_version_id")
        if capability_version < 1:
            raise RunnerFactContractError("capability_version must be positive")
        if not _LOWER_HEX_64.fullmatch(manifest_digest):
            raise RunnerFactContractError("manifest_digest must be lowercase SHA-256")
        idempotency = idempotency_key or uuid4()
        public_key_digest = _sha256_hex(self.public_key_bytes)
        proof = "\n".join(
            (
                REGISTRATION_SIGNING_DOMAIN,
                f"tenant_id={tenant}",
                f"runner_id={runner}",
                f"capability_version_id={capability_id}",
                f"capability_version={capability_version}",
                f"manifest_digest={manifest_digest}",
                f"key_id={self.key_id}",
                "algorithm=ed25519",
                f"public_key_sha256={public_key_digest}",
                f"idempotency_key={idempotency}",
            )
        )
        return RunnerFactRegistrationRequest(
            idempotency_key=idempotency,
            body={
                "capability_version_id": capability_id,
                "capability_version": capability_version,
                "manifest_digest": manifest_digest,
                "key_id": self.key_id,
                "public_key_base64": base64.b64encode(self.public_key_bytes).decode("ascii"),
                "proof_signature_base64": base64.b64encode(
                    self._private_key.sign(proof.encode("utf-8"))
                ).decode("ascii"),
            },
        )

    def publication_request(
        self,
        *,
        tenant_id: str,
        runner_id: UUID,
        capability_manifest: Mapping[str, Any],
        capability_version: int,
        capability_version_id: UUID | None = None,
        idempotency_key: UUID | None = None,
    ) -> RunnerCapabilityPublicationRequest:
        """Create one exact capability-publication V1 plus initial key PoP request."""
        tenant = _non_empty(tenant_id, "tenant_id")
        runner = _uuid(runner_id, "runner_id")
        capability_id_value = capability_version_id or uuid4()
        capability_id = _uuid(capability_id_value, "capability_version_id")
        idempotency = idempotency_key or uuid4()
        if idempotency.int == 0:
            raise RunnerFactContractError("idempotency_key must not be nil")
        if type(capability_version) is not int or capability_version < 1:
            raise RunnerFactContractError("capability_version must be a positive integer")
        manifest = dict(capability_manifest)
        manifest_digest = _sha256_hex(_canonical_json_bytes(manifest))
        public_key_digest = _sha256_hex(self.public_key_bytes)
        proof = "\n".join(
            (
                PUBLICATION_SIGNING_DOMAIN,
                f"tenant_id={tenant}",
                f"runner_id={runner}",
                f"capability_version_id={capability_id}",
                f"capability_version={capability_version}",
                f"manifest_digest={manifest_digest}",
                f"key_id={self.key_id}",
                "algorithm=ed25519",
                f"public_key_sha256={public_key_digest}",
                f"idempotency_key={idempotency}",
            )
        )
        body = {
            "capability_version_id": capability_id,
            "capability_version": capability_version,
            "capability_manifest": manifest,
            "manifest_digest": manifest_digest,
            "key_id": self.key_id,
            "public_key_base64": base64.b64encode(self.public_key_bytes).decode("ascii"),
            "proof_signature_base64": base64.b64encode(
                self._private_key.sign(proof.encode("utf-8"))
            ).decode("ascii"),
        }
        return RunnerCapabilityPublicationRequest(
            idempotency_key=idempotency,
            capability_version_id=capability_id_value,
            capability_version=capability_version,
            manifest_digest=manifest_digest,
            body=body,
        )


def execution_fill(
    *,
    venue: str,
    venue_trade_id: str,
    venue_order_id: str,
    instrument: str,
    side: str,
    quantity: Decimal | str | int,
    price: Decimal | str | int,
    fee: Decimal | str | int,
    currency: str,
    occurred_at: datetime | str,
    client_order_id: str | None = None,
    event_id: UUID | str,
    fee_currency: str | None = None,
) -> dict[str, Any]:
    result = {
        "kind": "execution_fill",
        "event_id": _uuid(event_id, "event_id"),
        "venue": _identifier(venue, "venue", _MAX_VENUE_BYTES),
        "venue_trade_id": _identifier(venue_trade_id, "venue_trade_id", _MAX_VENUE_ID_BYTES),
        "client_order_id": (
            _identifier(client_order_id, "client_order_id", _MAX_VENUE_ID_BYTES)
            if client_order_id
            else None
        ),
        "venue_order_id": _identifier(venue_order_id, "venue_order_id", _MAX_VENUE_ID_BYTES),
        "instrument": _identifier(instrument, "instrument", _MAX_INSTRUMENT_BYTES),
        "side": _side(side),
        "quantity": _decimal(quantity, "quantity", positive=True, bounded=True),
        "price": _decimal(price, "price", bounded=True),
        "fee": _signed_decimal(fee, "fee", bounded=True),
        "currency": _currency(currency),
        "occurred_at": _timestamp(occurred_at, "occurred_at"),
    }

    if fee_currency is not None and fee_currency != currency:
        result["fee_currency"] = _currency(fee_currency)
    return result


def runner_fact_event_id(*parts: object) -> UUID:
    rendered = [str(part).strip() for part in parts]
    if not rendered or any(not part for part in rendered):
        raise RunnerFactContractError("deterministic event identity parts must be non-empty")
    return uuid5(RUNNER_FACT_EVENT_NAMESPACE, "\0".join(rendered))


def signed_strategy_signal_fact(
    authority: RunnerFactAuthority,
    identity: RunnerFactIdentity,
    *,
    fact_id: UUID | str,
    instrument: str,
    timeframe: str,
    direction: Literal["long", "short", "flat"],
    occurred_at: datetime | str,
    source_sequence: int,
    input_digest: str,
    strategy_version: str,
    trace_id: UUID | str,
    client_order_id: str | None = None,
    **decision: Any,
) -> dict[str, Any]:
    """Build one independently signed, scope-complete strategy signal fact.

    ``decision`` holds the optional decision fields; native quantities come with
    their multiplier and the base-asset quantities are computed here. A field
    left out, or given as None, is not written.

    The dedicated subject preserves RunnerFact V1 compatibility: consumers that
    only understand the canonical batch contract never receive this envelope.
    """

    if direction not in {"long", "short", "flat"}:
        raise RunnerFactContractError("direction must be long, short, or flat")
    if type(source_sequence) is not int or source_sequence < 1:
        raise RunnerFactContractError("source_sequence must be a positive integer")
    if not _LOWER_HEX_64.fullmatch(input_digest):
        raise RunnerFactContractError("input_digest must be lowercase SHA-256")
    normalized_strategy_version = _non_empty(strategy_version, "strategy_version")
    normalized_instrument = _non_empty(instrument, "instrument")
    normalized_timeframe = _non_empty(timeframe, "timeframe")
    normalized_client_order_id = (
        _non_empty(client_order_id, "client_order_id") if client_order_id else None
    )
    if len(normalized_strategy_version) > 120:
        raise RunnerFactContractError("strategy_version exceeds 120 characters")
    if len(normalized_instrument) > 120:
        raise RunnerFactContractError("instrument exceeds 120 characters")
    if len(normalized_timeframe) > 32:
        raise RunnerFactContractError("timeframe exceeds 32 characters")
    if normalized_client_order_id is not None and len(normalized_client_order_id) > 512:
        raise RunnerFactContractError("client_order_id exceeds 512 characters")
    runner_id = str(authority.runner_id)
    subject = (
        "crucible.runner.strategy-signal.v1."
        f"{authority.tenant_id}.{runner_id}.{authority.trading_mode}"
    )
    payload = strategy_signal_signing_payload(
        {
            "schema_version": RUNNER_STRATEGY_SIGNAL_SCHEMA_VERSION,
            "fact_id": _uuid(fact_id, "fact_id"),
            "subject": subject,
            "tenant_id": authority.tenant_id,
            "trading_mode": authority.trading_mode,
            "runner_id": runner_id,
            "deployment_instance_id": str(authority.deployment_instance_id),
            "deployment_spec_id": str(authority.deployment_spec_id),
            "deployment_spec_digest": authority.deployment_spec_digest,
            "generation": authority.generation,
            "strategy_id": str(authority.strategy_id),
            "capability_version_id": str(authority.capability_version_id),
            "capability_version": authority.capability_version,
            "capability_manifest_digest": authority.capability_manifest_digest,
            "strategy_version": normalized_strategy_version,
            "instrument": normalized_instrument,
            "client_order_id": normalized_client_order_id,
            "timeframe": normalized_timeframe,
            "direction": direction,
            "occurred_at": _timestamp(occurred_at, "occurred_at"),
            "source_sequence": source_sequence,
            "input_digest": input_digest,
            "trace_id": _uuid(trace_id, "trace_id"),
            "key_id": identity.key_id,
            **_signal_decision(decision),
        }
    )
    return {
        **payload,
        "signature": identity.sign_strategy_signal_payload(_canonical_json_bytes(payload)),
    }


def settlement_fill(
    *,
    event_id: UUID | str,
    fill_id: UUID | str,
    order_type: str,
    category: str,
    price: Decimal | str | int,
    avg_fill_price: Decimal | str | int,
    currency: str,
    filled_at: datetime | str,
) -> dict[str, Any]:
    return {
        "kind": "fill",
        "event_id": _uuid(event_id, "event_id"),
        "fill_id": _uuid(fill_id, "fill_id"),
        "order_type": _identifier(order_type, "order_type", _MAX_ORDER_LABEL_BYTES),
        "category": _identifier(category, "category", _MAX_ORDER_LABEL_BYTES),
        "price": _decimal(price, "price", bounded=True),
        "avg_fill_price": _decimal(avg_fill_price, "avg_fill_price", bounded=True),
        "currency": _currency(currency),
        "filled_at": _timestamp(filled_at, "filled_at"),
    }


def position_closed(
    *,
    event_id: UUID | str,
    position_id: UUID | str,
    realized_pnl: Decimal | str | int,
    currency: str,
    opened_at: datetime | str,
    closed_at: datetime | str,
) -> dict[str, Any]:
    opened = _timestamp(opened_at, "opened_at")
    closed = _timestamp(closed_at, "closed_at")
    if datetime.fromisoformat(closed.replace("Z", "+00:00")) < datetime.fromisoformat(
        opened.replace("Z", "+00:00")
    ):
        raise RunnerFactContractError("closed_at must not precede opened_at")
    return {
        "kind": "position_closed",
        "event_id": _uuid(event_id, "event_id"),
        "position_id": _uuid(position_id, "position_id"),
        "realized_pnl": _signed_decimal(realized_pnl, "realized_pnl", bounded=True),
        "currency": _currency(currency),
        "opened_at": opened,
        "closed_at": closed,
    }


def settlement_fee(
    *,
    event_id: UUID | str,
    fill_id: UUID | str,
    amount: Decimal | str | int,
    currency: str,
    assessed_at: datetime | str,
) -> dict[str, Any]:
    return {
        "kind": "fee",
        "event_id": _uuid(event_id, "event_id"),
        "fill_id": _uuid(fill_id, "fill_id"),
        "amount": _signed_decimal(amount, "amount", bounded=True),
        "currency": _currency(currency),
        "assessed_at": _timestamp(assessed_at, "assessed_at"),
    }


def equity_snapshot(
    *,
    event_id: UUID | str,
    amount: Decimal | str | int,
    currency: str,
    observed_at: datetime | str,
    trading_gate: str,
    account_inventory: Mapping[str, Any],
) -> dict[str, Any]:
    from custos.core.opening_inventory_contract import normalize_opening_inventory

    if trading_gate not in {"awaiting_release", "released"}:
        raise RunnerFactContractError("equity trading_gate is outside the opening contract")
    normalized_amount = _signed_decimal(amount, "amount", bounded=True)
    normalized_currency = _currency(currency)
    try:
        normalized_time = normalize_utc_timestamp(observed_at)
    except (TypeError, ValueError) as exc:
        raise RunnerFactContractError("observed_at must be RFC3339 with a timezone") from exc
    return {
        "kind": "equity_snapshot",
        "event_id": _uuid(event_id, "event_id"),
        "amount": normalized_amount,
        "currency": normalized_currency,
        "observed_at": normalized_time,
        "trading_gate": trading_gate,
        "account_inventory": normalize_opening_inventory(
            account_inventory,
            amount=normalized_amount,
            currency=normalized_currency,
            observed_at=normalized_time,
        ),
    }


def position_snapshot(
    *,
    event_id: UUID | str,
    positions: Sequence[Mapping[str, Any]],
    observed_at: datetime | str,
) -> dict[str, Any]:
    try:
        normalized_time = normalize_utc_timestamp(observed_at)
    except (TypeError, ValueError) as exc:
        raise RunnerFactContractError("observed_at must be RFC3339 with a timezone") from exc
    normalized = [
        {
            "instrument": _identifier(
                row.get("instrument"), "positions.instrument", _MAX_INSTRUMENT_BYTES
            ),
            "quantity": _signed_decimal(row.get("quantity"), "positions.quantity", bounded=True),
            "mark_price": _decimal(row.get("mark_price"), "positions.mark_price", bounded=True),
            "currency": _currency(row.get("currency")),
        }
        for row in positions
    ]
    normalized.sort(key=lambda row: str(row["instrument"]))
    _require_unique(normalized, "instrument", "positions")
    return {
        "kind": "position_snapshot",
        "event_id": _uuid(event_id, "event_id"),
        "positions": normalized,
        "observed_at": normalized_time,
    }


def valuation_checkpoint(
    *,
    event_id: UUID | str,
    checkpoint_id: UUID | str,
    venue_snapshot_id: UUID | str,
    venue: str,
    currency: str,
    venue_watermark: str,
    collection_started_at: datetime | str,
    observed_at: datetime | str,
    internal_equity: Decimal | str | int,
    venue_wallet_balance: Decimal | str | int,
    positions: Sequence[Mapping[str, Any]],
    cash_inventory: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Bind both ledgers to one owner-observed mark set in one signed fact."""

    checkpoint_currency = _currency(currency)
    started = _timestamp(collection_started_at, "collection_started_at")
    observed = _timestamp(observed_at, "observed_at")
    if datetime.fromisoformat(started.replace("Z", "+00:00")) > datetime.fromisoformat(
        observed.replace("Z", "+00:00")
    ):
        raise RunnerFactContractError("collection_started_at must not follow observed_at")
    normalized_positions = [
        {
            "instrument": _identifier(
                row.get("instrument"), "positions.instrument", _MAX_INSTRUMENT_BYTES
            ),
            "currency": _currency(row.get("currency")),
            "internal_quantity": _signed_decimal(
                row.get("internal_quantity"), "positions.internal_quantity", bounded=True
            ),
            "internal_avg_entry_price": _decimal(
                row.get("internal_avg_entry_price"),
                "positions.internal_avg_entry_price",
                bounded=True,
            ),
            "internal_mark_price": _decimal(
                row.get("internal_mark_price"),
                "positions.internal_mark_price",
                positive=True,
                bounded=True,
            ),
            "venue_quantity": _signed_decimal(
                row.get("venue_quantity"), "positions.venue_quantity", bounded=True
            ),
            "venue_avg_entry_price": _decimal(
                row.get("venue_avg_entry_price"), "positions.venue_avg_entry_price", bounded=True
            ),
            "common_mark_price": _decimal(
                row.get("common_mark_price"),
                "positions.common_mark_price",
                positive=True,
                bounded=True,
            ),
        }
        for row in positions
    ]
    if any(row["currency"] != checkpoint_currency for row in normalized_positions):
        raise RunnerFactContractError("checkpoint position currency differs from checkpoint")
    normalized_positions.sort(key=lambda row: str(row["instrument"]))
    instruments = [str(row["instrument"]) for row in normalized_positions]
    if len(instruments) != len(set(instruments)):
        raise RunnerFactContractError("checkpoint positions contains duplicate instrument")

    digest_payload = {
        "checkpoint_id": _uuid(checkpoint_id, "checkpoint_id"),
        "venue_snapshot_id": _uuid(venue_snapshot_id, "venue_snapshot_id"),
        "venue": _identifier(venue, "venue", _MAX_VENUE_BYTES),
        "currency": checkpoint_currency,
        "venue_watermark": _identifier(venue_watermark, "venue_watermark", _MAX_WATERMARK_BYTES),
        "collection_started_at": started,
        "observed_at": observed,
        "internal_equity": _signed_decimal(internal_equity, "internal_equity", bounded=True),
        "venue_wallet_balance": _signed_decimal(
            venue_wallet_balance, "venue_wallet_balance", bounded=True
        ),
        "positions": normalized_positions,
    }
    if cash_inventory is not None:
        if positions:
            raise RunnerFactContractError("cash checkpoint cannot claim derivative positions")
        inventory = [
            {
                "asset": _currency(row.get("asset")),
                "internal_quantity": _decimal(
                    row.get("internal_quantity"), "inventory.internal_quantity", bounded=True
                ),
                "venue_quantity": _decimal(
                    row.get("venue_quantity"), "inventory.venue_quantity", bounded=True
                ),
                "internal_mark_price": _decimal(
                    row.get("internal_mark_price"),
                    "inventory.internal_mark_price",
                    positive=True,
                    bounded=True,
                ),
                "common_mark_price": _decimal(
                    row.get("common_mark_price"),
                    "inventory.common_mark_price",
                    positive=True,
                    bounded=True,
                ),
            }
            for row in cash_inventory
        ]
        inventory.sort(key=lambda row: row["asset"])
        _require_unique(inventory, "asset", "cash_inventory")
        quote = next((row for row in inventory if row["asset"] == checkpoint_currency), None)
        if (
            quote is None
            or Decimal(quote["internal_mark_price"]) != 1
            or Decimal(quote["common_mark_price"]) != 1
        ):
            raise RunnerFactContractError(
                "cash checkpoint requires unit-priced settlement inventory"
            )
        if Decimal(quote["venue_quantity"]) != Decimal(digest_payload["venue_wallet_balance"]):
            raise RunnerFactContractError("cash wallet differs from settlement inventory")
        valued = sum(
            (
                Decimal(row["internal_quantity"]) * Decimal(row["internal_mark_price"])
                for row in inventory
            ),
            Decimal(0),
        )
        if valued != Decimal(digest_payload["internal_equity"]):
            raise RunnerFactContractError("cash inventory does not reproduce internal equity")
        digest_payload["cash_inventory"] = inventory
    return {
        "kind": "RunnerValuationCheckpointFact.v1",
        "event_id": _uuid(event_id, "event_id"),
        **digest_payload,
        "checkpoint_digest": _sha256_hex(_canonical_json_bytes(digest_payload)),
    }


def heartbeat(
    *,
    event_id: UUID | str,
    status: str,
    observed_at: datetime | str,
) -> dict[str, Any]:
    normalized = _non_empty(status, "status").lower()
    if normalized not in {"online", "degraded", "offline"}:
        raise RunnerFactContractError("heartbeat status must be online, degraded, or offline")
    return {
        "kind": "heartbeat",
        "event_id": _uuid(event_id, "event_id"),
        "status": normalized,
        "observed_at": _timestamp(observed_at, "observed_at"),
    }


def settlement_period_closed(
    *,
    event_id: UUID | str,
    period: str,
    closed_at: datetime | str,
) -> dict[str, Any]:
    return {
        "kind": "period_closed",
        "event_id": _uuid(event_id, "event_id"),
        "period": _settlement_period(period),
        "closed_at": _timestamp(closed_at, "closed_at"),
    }


def terminal_valuation_reason_code(candidates: Collection[str]) -> str:
    """Return the one reason a terminal valuation carries when several hold."""

    reasons = set(candidates)
    unknown = reasons - set(TERMINAL_VALUATION_REASON_CODES)
    if not reasons or unknown:
        raise RunnerFactContractError(
            "terminal valuation reason candidates must be a non-empty set of known reasons"
        )
    return next(code for code in TERMINAL_VALUATION_REASON_CODES if code in reasons)


def terminal_valuation_event_id(authority: RunnerFactAuthority, command_fingerprint: str) -> UUID:
    """One stop command has one terminal valuation identity, whatever it says."""

    return runner_fact_event_id(
        authority.stream_key,
        "terminal_valuation",
        authority.generation,
        _terminal_digest(command_fingerprint, "command_fingerprint"),
    )


def _terminal_digest(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _LOWER_HEX_64.fullmatch(value):
        raise RunnerFactContractError(f"{field} must be 64 lowercase hexadecimal characters")
    return value


def _terminal_instant(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _optional_terminal_timestamp(value: datetime | str | None, field: str) -> str | None:
    return None if value is None else _timestamp(value, field)


def _terminal_mapping(value: Any, fields: frozenset[str], field: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping) or set(value) != fields:
        raise RunnerFactContractError(f"{field} must hold exactly {', '.join(sorted(fields))}")
    return value


def _terminal_wire_decimal(value: Any, field: str, *, signed: bool) -> str:
    """A decimal the consumer can hold exactly; a source float is refused, never rounded."""

    if not signed:
        return _decimal(value, field, bounded=True)
    _signed_decimal(value, field)
    return _render_decimal(Decimal(str(value)), field, bounded=True)


def _terminal_account_scope(value: Any) -> dict[str, Any]:
    scope = _terminal_mapping(value, _TERMINAL_ACCOUNT_SCOPE_FIELDS, "account_scope")
    wallet_type = scope["wallet_type"]
    return {
        "venue": _non_empty(scope["venue"], "account_scope.venue"),
        "credential_scope_id": _uuid(
            scope["credential_scope_id"], "account_scope.credential_scope_id"
        ),
        "credential_scope_digest": _terminal_digest(
            scope["credential_scope_digest"], "account_scope.credential_scope_digest"
        ),
        "sub_account": _sub_account(scope["sub_account"], "account_scope.sub_account"),
        "wallet_type": (
            None if wallet_type is None else _wallet_type(wallet_type, "account_scope.wallet_type")
        ),
    }


def _terminal_equity(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    equity = _terminal_mapping(value, frozenset({"amount", "currency"}), "equity")
    return {
        "amount": _terminal_wire_decimal(equity["amount"], "equity.amount", signed=True),
        "currency": _currency(equity["currency"]),
    }


def _terminal_positions(value: Any) -> list[dict[str, Any]] | None:
    if value is None:
        return None
    if isinstance(value, (str, bytes, Mapping)) or not isinstance(value, Sequence):
        raise RunnerFactContractError("open_positions must be an array or null")
    positions = []
    for row in value:
        position = _terminal_mapping(row, _TERMINAL_POSITION_FIELDS, "open_positions[]")
        positions.append(
            {
                "instrument": _non_empty(position["instrument"], "open_positions.instrument"),
                "quantity": _terminal_wire_decimal(
                    position["quantity"], "open_positions.quantity", signed=True
                ),
                "mark_price": _terminal_wire_decimal(
                    position["mark_price"], "open_positions.mark_price", signed=False
                ),
                "currency": _currency(position["currency"]),
            }
        )
    positions.sort(key=lambda row: str(row["instrument"]))
    _require_unique(positions, "instrument", "open_positions")
    return positions


def _terminal_prior_equity(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    prior = _terminal_mapping(value, _TERMINAL_PRIOR_EQUITY_FIELDS, "prior_equity")
    seq = prior["seq"]
    if type(seq) is not int or seq < 1:
        raise RunnerFactContractError("prior_equity.seq must be a positive integer")
    try:
        observed_at = normalize_utc_timestamp(prior["observed_at"])
    except (TypeError, ValueError) as exc:
        raise RunnerFactContractError("prior_equity.observed_at must be RFC3339") from exc
    return {
        "event_id": _uuid(prior["event_id"], "prior_equity.event_id"),
        "seq": seq,
        # A copy of an already signed equity snapshot, so it keeps that fact's rule.
        "amount": _signed_decimal(prior["amount"], "prior_equity.amount", bounded=True),
        "currency": _currency(prior["currency"]),
        "observed_at": observed_at,
    }


def terminal_valuation(
    *,
    authority: RunnerFactAuthority,
    issuer_key_id: str,
    command_fingerprint: str,
    closes_generation: int | None,
    outcome: Literal["confirmed", "valuation_unconfirmed"],
    reason_code: str | None,
    account_scope: Mapping[str, Any],
    valuation_source: Literal["venue_account", "simulated_account"],
    position_policy: Literal["flatten", "preserve"],
    stop_requested_at: datetime | str,
    valuation_observed_at: datetime | str | None,
    marks_oldest_at: datetime | str | None,
    stop_effective_at: datetime | str | None,
    equity: Mapping[str, Any] | None,
    open_positions: Sequence[Mapping[str, Any]] | None,
    prior_equity: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Build the fact that a signed stop left the instance not running.

    ``confirmed`` also asserts a reliable valuation read at that same boundary.
    ``valuation_unconfirmed`` seals the stream without one, carrying the single
    reason chosen by :func:`terminal_valuation_reason_code`. The fact is built
    only once the node is known not to be running; it is never a substitute for
    the local stop. Every value is checked against the consumer's wire range
    here, so a fact that would be refused downstream is never signed.
    """

    if not isinstance(authority, RunnerFactAuthority):
        raise RunnerFactContractError("terminal valuation authority must be a RunnerFactAuthority")
    if outcome not in {"confirmed", "valuation_unconfirmed"}:
        raise RunnerFactContractError("outcome must be confirmed or valuation_unconfirmed")
    confirmed = outcome == "confirmed"
    if confirmed and reason_code is not None:
        raise RunnerFactContractError("a confirmed terminal valuation has no reason_code")
    if not confirmed and reason_code not in TERMINAL_VALUATION_REASON_CODES:
        raise RunnerFactContractError("an unconfirmed terminal valuation needs a known reason_code")
    if valuation_source not in {"venue_account", "simulated_account"}:
        raise RunnerFactContractError("valuation_source must be venue_account or simulated_account")
    if valuation_source == "simulated_account" and authority.trading_mode != "sandbox":
        raise RunnerFactContractError("simulated_account valuation is accepted only in sandbox")
    if position_policy not in {"flatten", "preserve"}:
        raise RunnerFactContractError("position_policy must be flatten or preserve")
    if closes_generation is not None and (
        type(closes_generation) is not int or not 1 <= closes_generation < authority.generation
    ):
        raise RunnerFactContractError(
            "closes_generation must be a positive generation before the stop generation"
        )
    if confirmed and closes_generation is None:
        raise RunnerFactContractError("a confirmed terminal valuation needs closes_generation")
    if reason_code == "no_prior_running_generation" and closes_generation is not None:
        raise RunnerFactContractError(
            "closes_generation must be null when there was no running generation"
        )

    requested = _timestamp(stop_requested_at, "stop_requested_at")
    observed = _optional_terminal_timestamp(valuation_observed_at, "valuation_observed_at")
    oldest_mark = _optional_terminal_timestamp(marks_oldest_at, "marks_oldest_at")
    effective = _optional_terminal_timestamp(stop_effective_at, "stop_effective_at")
    equity_value = _terminal_equity(equity)
    positions = _terminal_positions(open_positions)
    prior = _terminal_prior_equity(prior_equity)

    if effective is not None and _terminal_instant(effective) < _terminal_instant(requested):
        raise RunnerFactContractError("stop_effective_at must not precede stop_requested_at")
    if confirmed:
        if observed is None or effective is None:
            raise RunnerFactContractError(
                "a confirmed terminal valuation needs valuation_observed_at and stop_effective_at"
            )
        if equity_value is None:
            raise RunnerFactContractError("a confirmed terminal valuation needs equity")
        if positions is None:
            raise RunnerFactContractError("a confirmed terminal valuation needs open_positions")
        if prior is None:
            raise RunnerFactContractError("a confirmed terminal valuation needs prior_equity")
        _require_terminal_time_order(requested, observed, oldest_mark, effective, prior)
        if position_policy == "flatten" and positions:
            raise RunnerFactContractError("a flatten stop cannot leave open positions")
        if oldest_mark is None and positions:
            raise RunnerFactContractError(
                "marks_oldest_at must be the oldest mark when positions are open"
            )
    else:
        for field, value in (
            ("valuation_observed_at", observed),
            ("marks_oldest_at", oldest_mark),
            ("equity", equity_value),
            ("open_positions", positions),
        ):
            if value is not None:
                raise RunnerFactContractError(f"{field} must be null without a confirmed valuation")
        if reason_code == "no_prior_signed_equity" and prior is not None:
            raise RunnerFactContractError(
                "prior_equity must be null when no equity snapshot was signed"
            )

    body: dict[str, Any] = {
        "tenant_id": authority.tenant_id,
        "mode": authority.trading_mode,
        "runner_id": _uuid(authority.runner_id, "runner_id"),
        "deployment_instance_id": _uuid(authority.deployment_instance_id, "deployment_instance_id"),
        "deployment_spec_id": _uuid(authority.deployment_spec_id, "deployment_spec_id"),
        "deployment_spec_digest": authority.deployment_spec_digest,
        "generation": authority.generation,
        "issuer_key_id": _non_empty(issuer_key_id, "issuer_key_id"),
        "command_fingerprint": _terminal_digest(command_fingerprint, "command_fingerprint"),
        "closes_generation": closes_generation,
        "outcome": outcome,
        "reason_code": reason_code,
        "account_scope": _terminal_account_scope(account_scope),
        "valuation_source": valuation_source,
        "position_policy": position_policy,
        "period": (
            _terminal_instant(effective).strftime("%Y-%m")
            if confirmed and effective is not None
            else None
        ),
        "stop_requested_at": requested,
        "valuation_observed_at": observed,
        "marks_oldest_at": oldest_mark,
        "stop_effective_at": effective,
        "equity": equity_value,
        "open_positions": positions,
        "prior_equity": prior,
    }
    return {
        "kind": TERMINAL_VALUATION_KIND,
        "event_id": str(terminal_valuation_event_id(authority, command_fingerprint)),
        **body,
        "valuation_digest": _sha256_hex(_canonical_json_bytes(body)),
    }


@dataclass(frozen=True, slots=True)
class TerminalValuationSettings:
    """A runner that declared terminal valuation in its capability manifest.

    ``venue_for_connector`` names the venue an account scope belongs to, from the
    signed connector, without consulting any runtime state of the stopped node.
    """

    venue_for_connector: Callable[[str], str]


def stop_boundary_terminal_valuation(
    *,
    authority: RunnerFactAuthority,
    issuer_key_id: str,
    command_fingerprint: str,
    closes_generation: int | None,
    account_scope: Mapping[str, Any],
    valuation_source: Literal["venue_account", "simulated_account"],
    position_policy: Literal["flatten", "preserve"],
    boundary: EngineStopBoundary,
    causes: Collection[str],
    prior_equity: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Decide what a completed stop can confirm, and build that one fact.

    ``causes`` are what the stop itself could not establish. Every further
    reason is derived here from the durable inputs and the boundary read; when
    none holds, a ``confirmed`` fact is built, and a value outside the wire
    contract falls back to ``valuation_out_of_contract`` only then, so the
    precedence of reasons decides the bytes.
    """

    if not boundary.reaped:
        raise RunnerFactContractError("a stop that was not reaped has no terminal valuation")
    reasons = set(causes)
    if reasons - set(TERMINAL_VALUATION_REASON_CODES):
        raise RunnerFactContractError("stop causes must be terminal valuation reasons")
    if closes_generation is None:
        reasons.add("no_prior_running_generation")
    if prior_equity is None:
        reasons.add("no_prior_signed_equity")
    valuation = boundary.valuation
    if valuation is None:
        if not reasons:
            reasons.add("valuation_unreliable")
    else:
        if valuation.open_positions and valuation.marks_oldest_at is None:
            reasons.add("valuation_unreliable")
        if position_policy == "flatten" and valuation.open_positions:
            reasons.add("valuation_unreliable")
        if not _within_terminal_gap(valuation.observed_at, valuation.marks_oldest_at, boundary):
            reasons.add("valuation_gap_exceeded")
    common: dict[str, Any] = {
        "authority": authority,
        "issuer_key_id": issuer_key_id,
        "command_fingerprint": command_fingerprint,
        "closes_generation": closes_generation,
        "account_scope": account_scope,
        "valuation_source": valuation_source,
        "position_policy": position_policy,
        "stop_requested_at": boundary.stop_requested_at,
        "prior_equity": prior_equity,
    }
    if not reasons and valuation is not None:
        try:
            return terminal_valuation(
                **common,
                outcome="confirmed",
                reason_code=None,
                valuation_observed_at=valuation.observed_at,
                marks_oldest_at=valuation.marks_oldest_at,
                stop_effective_at=boundary.stop_effective_at,
                equity={"amount": valuation.equity, "currency": valuation.currency},
                open_positions=valuation.open_positions,
            )
        except RunnerFactContractError as exc:
            _log.warning(
                "terminal_valuation_out_of_contract",
                deployment_instance_id=str(authority.deployment_instance_id),
                generation=authority.generation,
                error=str(exc),
            )
            reasons.add("valuation_out_of_contract")
    return terminal_valuation(
        **common,
        outcome="valuation_unconfirmed",
        reason_code=terminal_valuation_reason_code(reasons),
        valuation_observed_at=None,
        marks_oldest_at=None,
        # After a process exit the moment the node stopped is not known.
        stop_effective_at=(
            None if "process_exit_before_confirmation" in reasons else boundary.stop_effective_at
        ),
        equity=None,
        open_positions=None,
    )


def _within_terminal_gap(
    observed_at: datetime, marks_oldest_at: datetime | None, boundary: EngineStopBoundary
) -> bool:
    limit = MAX_TERMINAL_VALUATION_GAP_SECONDS
    effective_at = boundary.stop_effective_at
    if effective_at is None or effective_at < observed_at:
        return False
    if (effective_at - observed_at).total_seconds() > limit:
        return False
    if marks_oldest_at is None:
        return True
    return (
        marks_oldest_at <= observed_at and (observed_at - marks_oldest_at).total_seconds() <= limit
    )


def _require_terminal_time_order(
    requested: str,
    observed: str,
    oldest_mark: str | None,
    effective: str,
    prior: Mapping[str, Any],
) -> None:
    limit = MAX_TERMINAL_VALUATION_GAP_SECONDS
    observed_at = _terminal_instant(observed)
    if _terminal_instant(requested) > observed_at:
        raise RunnerFactContractError("stop_requested_at must not follow valuation_observed_at")
    effective_at = _terminal_instant(effective)
    if effective_at < observed_at or (effective_at - observed_at).total_seconds() > limit:
        raise RunnerFactContractError(
            "stop_effective_at must be within the valuation gap after valuation_observed_at"
        )
    if oldest_mark is not None:
        mark_at = _terminal_instant(oldest_mark)
        if mark_at > observed_at or (observed_at - mark_at).total_seconds() > limit:
            raise RunnerFactContractError(
                "marks_oldest_at must be within the valuation gap before valuation_observed_at"
            )
    if utc_timestamp_key(str(prior["observed_at"])) > utc_timestamp_key(observed):
        raise RunnerFactContractError("prior_equity must not follow the terminal valuation")


def _require_terminal_valuation_batch(
    authority: RunnerFactAuthority,
    identity: RunnerFactIdentity,
    facts: Sequence[Mapping[str, Any]],
) -> None:
    """Refuse a terminal valuation the consumer would refuse, before it is signed."""

    positions = [
        index for index, fact in enumerate(facts) if fact.get("kind") == TERMINAL_VALUATION_KIND
    ]
    if not positions:
        return
    if positions != [len(facts) - 1]:
        raise RunnerFactContractError(
            "a terminal valuation must be the single last fact of its batch"
        )
    terminal = facts[-1]
    lifecycle = facts[-2] if len(facts) > 1 else {}
    if (
        lifecycle.get("kind") != "RunnerDeploymentLifecycleFact.v1"
        or lifecycle.get("lifecycle_state") != "stopped"
        or lifecycle.get("outcome") != "applied"
    ):
        raise RunnerFactContractError(
            "a terminal valuation must follow its lifecycle fact stopped and applied"
        )
    if lifecycle.get("command_fingerprint") != terminal.get("command_fingerprint"):
        raise RunnerFactContractError(
            "terminal valuation command_fingerprint differs from its lifecycle fact"
        )
    expected_identity = {
        "tenant_id": authority.tenant_id,
        "mode": authority.trading_mode,
        "runner_id": str(authority.runner_id),
        "deployment_instance_id": str(authority.deployment_instance_id),
        "deployment_spec_id": str(authority.deployment_spec_id),
        "deployment_spec_digest": authority.deployment_spec_digest,
        "generation": authority.generation,
        "issuer_key_id": identity.key_id,
    }
    for field, expected in expected_identity.items():
        if terminal.get(field) != expected:
            raise RunnerFactContractError(f"terminal valuation {field} differs from the batch")
    if set(terminal) != _TERMINAL_VALUATION_FIELDS:
        raise RunnerFactContractError("terminal valuation fields differ from the v1 contract")
    rebuilt = terminal_valuation(
        authority=authority,
        issuer_key_id=terminal["issuer_key_id"],
        command_fingerprint=terminal["command_fingerprint"],
        closes_generation=terminal["closes_generation"],
        outcome=terminal["outcome"],
        reason_code=terminal["reason_code"],
        account_scope=terminal["account_scope"],
        valuation_source=terminal["valuation_source"],
        position_policy=terminal["position_policy"],
        stop_requested_at=terminal["stop_requested_at"],
        valuation_observed_at=terminal["valuation_observed_at"],
        marks_oldest_at=terminal["marks_oldest_at"],
        stop_effective_at=terminal["stop_effective_at"],
        equity=terminal["equity"],
        open_positions=terminal["open_positions"],
        prior_equity=terminal["prior_equity"],
    )
    if terminal["event_id"] != rebuilt["event_id"]:
        raise RunnerFactContractError("terminal valuation event_id differs from its stop command")
    if terminal["valuation_digest"] != rebuilt["valuation_digest"]:
        raise RunnerFactContractError("terminal valuation valuation_digest differs from its body")
    if dict(terminal) != rebuilt:
        raise RunnerFactContractError("terminal valuation is not in canonical wire form")


def _wire_uuid(value: Any, field: str) -> str:
    """A UUID written the one way the consumer parses: lower case, hyphenated, a
    known version and the standard variant. Other spellings are normalised; a
    value that cannot be written that way is refused rather than signed."""

    rendered = _uuid(value, field)
    if not _WIRE_UUID.fullmatch(rendered):
        raise RunnerFactContractError(f"{field} must be a version 1-8 UUID of the standard variant")
    return rendered


def _enum(value: Any, allowed: tuple[str, ...], field: str) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise RunnerFactContractError(f"{field} must be one of {', '.join(allowed)}")
    return value


def _reason_code(value: Any, field: str = "reason_code") -> str:
    if not isinstance(value, str) or not _REASON_CODE.fullmatch(value):
        raise RunnerFactContractError(f"{field} must be a normalised code, not free text")
    return value


def _base_quantity(native: str, multiplier: str, field: str) -> str:
    """native * multiplier, exactly. Each factor already fits the consumer's
    decimal (at most 29 digits), so a 60-digit context never rounds; a product
    the consumer cannot hold is refused, never rounded into range."""

    with localcontext(Context(prec=60, traps=[Inexact, Rounded, InvalidOperation, Overflow])):
        product = Decimal(native) * Decimal(multiplier)
    return _render_decimal(product, field, bounded=True)


def _order_side(value: Any, field: str) -> str:
    if value not in {"buy", "sell"}:
        raise RunnerFactContractError(f"{field} must be buy or sell")
    return value


def _positive_quantity(value: Any, field: str) -> str:
    return _decimal(value, field, positive=True, bounded=True)


def _price(value: Any, field: str) -> str:
    return _decimal(value, field, bounded=True)


def _order_identifier(value: Any, field: str) -> str:
    return _identifier(value, field, _MAX_VENUE_ID_BYTES)


_ORDER_FIELD_RULES: Final[Mapping[str, Callable[[Any, str], Any]]] = MappingProxyType(
    {
        "instrument": lambda value, field: _identifier(value, field, _MAX_INSTRUMENT_BYTES),
        "side": lambda value, field: _order_side(value, field),
        "order_type": lambda value, field: _enum(value, ORDER_TYPES, field),
        "time_in_force": lambda value, field: _enum(value, ORDER_TIME_IN_FORCE, field),
        "reduce_only": lambda value, field: _required_bool(value, field),
        "order_purpose": lambda value, field: _enum(value, ORDER_PURPOSES, field),
        "execution_relation": lambda value, field: _enum(value, ORDER_EXECUTION_RELATIONS, field),
        "attribution_source": lambda value, field: _enum(value, ORDER_ATTRIBUTION_SOURCES, field),
        "signal_id": _wire_uuid,
        "unattributed_reason": lambda value, field: _enum(value, ORDER_UNATTRIBUTED_REASONS, field),
        "derived_signal_fact_id": _wire_uuid,
        "closes_signal_id": _wire_uuid,
        "parent_client_order_id": _order_identifier,
        "retry_of_client_order_id": _order_identifier,
        "replaces_client_order_id": _order_identifier,
        "exec_spawn_id": _order_identifier,
        "order_list_id": _order_identifier,
        "venue_parent_order_id": _order_identifier,
        "contingency_type": lambda value, field: _enum(value, ORDER_CONTINGENCY_TYPES, field),
        "quantity": _positive_quantity,
        "quantity_multiplier": _positive_quantity,
        "limit_price": _price,
        "trigger_price": _price,
        "requested_values_known": lambda value, field: _required_bool(value, field),
        "requested_quantity": _positive_quantity,
        "requested_limit_price": _price,
        "requested_trigger_price": _price,
        "reason_code": _reason_code,
        "last_trigger_price": _price,
        "voided_venue_trade_id": _order_identifier,
        "correction_id": _order_identifier,
        "voided_quantity": _positive_quantity,
        "is_reopened": lambda value, field: _required_bool(value, field),
        "from_reconciliation": lambda value, field: _required_bool(value, field),
        "order_status_after": lambda value, field: _enum(value, ORDER_STATUS_AFTER_VOID, field),
        "leaves_quantity_after": lambda value, field: _decimal(value, field, bounded=True),
        "commission_voided": lambda value, field: _signed_decimal(value, field, bounded=True),
        "commission_voided_currency": lambda value, field: _currency(value),
        "fill_commission": lambda value, field: _signed_decimal(value, field, bounded=True),
        "fill_commission_currency": lambda value, field: _currency(value),
    }
)


def _void_commission(fields: Mapping[str, Any]) -> None:
    """The engine's rule for a fill's cumulative commission correction.

    ``fill_commission`` is what the voided fill charged (absent when it charged
    nothing); ``commission_voided`` is how much of it is reversed so far. Each
    pair is present or absent as a whole. Checks that need the previous version
    of the same fill (the reversal does not shrink, and does not vanish once
    given) belong to the consumer's fold.
    """

    for amount, currency in (
        ("commission_voided", "commission_voided_currency"),
        ("fill_commission", "fill_commission_currency"),
    ):
        if (amount in fields) != (currency in fields):
            raise RunnerFactContractError(f"{amount} and {currency} come together")
    voided = fields.get("commission_voided")
    charged = fields.get("fill_commission")
    if charged is None:
        if voided is not None and Decimal(voided) != 0:
            raise RunnerFactContractError(
                "commission_voided must be absent or zero when the fill charged no commission"
            )
        return
    if voided is None:
        return
    if fields["commission_voided_currency"] != fields["fill_commission_currency"]:
        raise RunnerFactContractError("commission_voided is in another currency than the fill")
    reversed_amount, original = Decimal(voided), Decimal(charged)
    if (reversed_amount > 0) != (original > 0) or (reversed_amount < 0) != (original < 0):
        raise RunnerFactContractError("commission_voided must keep the sign of fill_commission")
    # copy_abs is exact; abs() rounds to the context's 28 digits, and both
    # amounts may carry 29.
    if reversed_amount.copy_abs() > original.copy_abs():
        raise RunnerFactContractError("commission_voided exceeds the fill's commission")


def _require_order_prices(order_type: str, fields: Mapping[str, Any]) -> None:
    limit_rule, trigger_rule, _, _ = ORDER_PRICE_RULES[order_type]
    for field, rule in (("limit_price", limit_rule), ("trigger_price", trigger_rule)):
        if rule == "required" and field not in fields:
            raise RunnerFactContractError(f"a {order_type} order needs {field}")
        if rule == "absent" and field in fields:
            raise RunnerFactContractError(f"a {order_type} order has no {field}")


def _require_order_attribution(fields: Mapping[str, Any]) -> None:
    source = fields["attribution_source"]
    if source == "order_tag":
        expected = {"signal_id"}
    elif source == "derived" and fields["order_purpose"] not in _PROTECTIVE_ORDER_PURPOSES:
        expected = {"derived_signal_fact_id"}
    else:
        expected = {"unattributed_reason"}
    present = _ORDER_ATTRIBUTION_LINKS & set(fields)
    if present != expected:
        raise RunnerFactContractError(
            f"attribution {source} for a {fields['order_purpose']} order carries exactly "
            + ", ".join(sorted(expected))
        )
    if (
        source == "derived"
        and fields["order_purpose"] in _PROTECTIVE_ORDER_PURPOSES
        and fields["unattributed_reason"] != "legacy_without_signal"
    ):
        raise RunnerFactContractError(
            "a protective order under a derived signal is legacy_without_signal"
        )


def _require_order_request(fields: Mapping[str, Any]) -> None:
    requested = _ORDER_REQUESTED & set(fields)
    if not fields["requested_values_known"]:
        if requested or "quantity_multiplier" in fields:
            raise RunnerFactContractError("an unknown request carries no requested values")
        return
    if not requested:
        raise RunnerFactContractError("a known request names at least one requested value")
    if ("requested_quantity" in fields) != ("quantity_multiplier" in fields):
        raise RunnerFactContractError("requested_quantity comes with quantity_multiplier")


def order_event_fact(
    authority: RunnerFactAuthority,
    *,
    order_event: str,
    client_order_id: str,
    source_event_id: UUID | str,
    occurred_at: datetime | str,
    **fields: Any,
) -> dict[str, Any]:
    """Build one RunnerOrderEventFact.v1.

    ``fields`` holds the event's own fields; a ``None`` value is the same as
    leaving the field out, and an absent field is not written. Which fields an
    event takes is ``ORDER_EVENT_FIELDS``. Native quantities come with the
    multiplier that turns them into base-asset quantities; the base quantities
    are computed here, exactly, so the runner has one place that converts.

    The event id is derived from the stream, the order, the event and its
    source event, so a replay of one engine event signs one fact.
    """

    if not isinstance(authority, RunnerFactAuthority):
        raise RunnerFactContractError("order event authority must be a RunnerFactAuthority")
    event = _enum(order_event, ORDER_EVENTS, "order_event")
    given = {name: value for name, value in fields.items() if value is not None}
    required, optional = ORDER_EVENT_FIELDS[event]
    unknown = set(given) - set(_ORDER_FIELD_RULES)
    if unknown:
        raise RunnerFactContractError(
            f"not {ORDER_EVENT_KIND} fields: {', '.join(sorted(unknown))}"
        )
    missing = required - set(given)
    if missing:
        raise RunnerFactContractError(f"{event} needs {', '.join(sorted(missing))}")
    extra = set(given) - required - optional
    if extra:
        raise RunnerFactContractError(f"{event} does not carry {', '.join(sorted(extra))}")
    normalized = {name: _ORDER_FIELD_RULES[name](value, name) for name, value in given.items()}

    if event in {"initialized", "refused"}:
        _require_order_prices(normalized["order_type"], normalized)
        _require_order_attribution(normalized)
    if event in {"modify_refused", "modify_rejected"}:
        _require_order_request(normalized)
    multiplier = normalized.get("quantity_multiplier")
    for native, base in (
        ("quantity", "base_quantity"),
        ("requested_quantity", "requested_base_quantity"),
        ("voided_quantity", "voided_base_quantity"),
        ("leaves_quantity_after", "leaves_base_quantity_after"),
    ):
        if native in normalized:
            if multiplier is None:
                raise RunnerFactContractError(f"{native} needs quantity_multiplier")
            normalized[base] = _base_quantity(normalized[native], multiplier, base)
    if event == "fill_voided":
        if normalized["order_status_after"] == "voided" and Decimal(
            normalized["leaves_quantity_after"]
        ):
            raise RunnerFactContractError("a voided order has nothing left to fill")
        _void_commission(normalized)

    order_id = _order_identifier(client_order_id, "client_order_id")
    source = _wire_uuid(source_event_id, "source_event_id")
    return {
        "kind": ORDER_EVENT_KIND,
        "event_id": str(
            runner_fact_event_id(authority.stream_key, "order_event", order_id, event, source)
        ),
        "order_event": event,
        "client_order_id": order_id,
        "source_event_id": source,
        "occurred_at": _timestamp(occurred_at, "occurred_at"),
        **normalized,
    }


def fill_correction_fact(
    authority: RunnerFactAuthority,
    *,
    fill_id: UUID | str,
    venue: str,
    voided_venue_trade_id: str,
    instrument: str,
    order_side: str,
    last_px: Decimal | str | int,
    source_event_id: UUID | str,
    correction_id: str,
    voided_quantity: Decimal | str | int,
    quantity_multiplier: Decimal | str | int,
    is_reopened: bool,
    from_reconciliation: bool,
    occurred_at: datetime | str,
    position_id: UUID | str | None = None,
    commission_voided: Decimal | str | int | None = None,
    commission_voided_currency: str | None = None,
    fill_commission: Decimal | str | int | None = None,
    fill_commission_currency: str | None = None,
) -> dict[str, Any]:
    """Build one RunnerFillCorrectionFact.v1: the settlement correction for a fill
    this instance signed and the engine has since voided.

    The quantities and commission are cumulative for the fill, as the engine
    reports them; the consumer applies the change since the version it applied.
    ``position_id`` names the position lifecycle the way ``position_closed`` does
    and is left out when the runner cannot tell which lifecycle the fill belongs
    to. Whether the fill was signed by this instance is the caller's check: any
    trade id yields a ``fill_id``, so this builder cannot see it.
    """

    if not isinstance(authority, RunnerFactAuthority):
        raise RunnerFactContractError("fill correction authority must be a RunnerFactAuthority")
    trade_id = _order_identifier(voided_venue_trade_id, "voided_venue_trade_id")
    # A reconciliation void without a local fill carries a synthetic trade id;
    # no fill of this instance was ever signed under it.
    if trade_id.startswith("VOID-"):
        raise RunnerFactContractError("a synthetic void trade id has no signed fill to correct")
    venue_name = _identifier(venue, "venue", _MAX_VENUE_BYTES)
    instrument_name = _identifier(instrument, "instrument", _MAX_INSTRUMENT_BYTES)
    source = _wire_uuid(source_event_id, "source_event_id")
    multiplier = _positive_quantity(quantity_multiplier, "quantity_multiplier")
    native = _positive_quantity(voided_quantity, "voided_quantity")
    commission: dict[str, Any] = {}
    for field, value, normalize in (
        ("commission_voided", commission_voided, _signed_decimal),
        ("fill_commission", fill_commission, _signed_decimal),
    ):
        if value is not None:
            commission[field] = normalize(value, field, bounded=True)
    for field, value in (
        ("commission_voided_currency", commission_voided_currency),
        ("fill_commission_currency", fill_commission_currency),
    ):
        if value is not None:
            commission[field] = _currency(value)
    _void_commission(commission)
    fact: dict[str, Any] = {
        "kind": FILL_CORRECTION_KIND,
        "event_id": str(
            runner_fact_event_id(
                authority.stream_key,
                "fill_correction",
                venue_name,
                instrument_name,
                trade_id,
                source,
            )
        ),
        "fill_id": _wire_uuid(fill_id, "fill_id"),
        "venue": venue_name,
        "voided_venue_trade_id": trade_id,
        "instrument": instrument_name,
        "order_side": _order_side(order_side, "order_side"),
        "last_px": _price(last_px, "last_px"),
        "source_event_id": source,
        "correction_id": _order_identifier(correction_id, "correction_id"),
        "voided_quantity": native,
        "voided_base_quantity": _base_quantity(native, multiplier, "voided_base_quantity"),
        "quantity_multiplier": multiplier,
        "is_reopened": _required_bool(is_reopened, "is_reopened"),
        "from_reconciliation": _required_bool(from_reconciliation, "from_reconciliation"),
        "occurred_at": _timestamp(occurred_at, "occurred_at"),
        **commission,
    }
    if position_id is not None:
        fact["position_id"] = _wire_uuid(position_id, "position_id")
    return fact


def venue_ledger_snapshot_facts(
    *,
    snapshot_id: UUID | str,
    venue: str,
    sub_account: str | None,
    source: str,
    watermark: str,
    coverage_from: datetime | str,
    observed_through: datetime | str,
    completeness: Mapping[str, Any],
    balances: Sequence[Mapping[str, Any]],
    positions: Sequence[Mapping[str, Any]],
    fills: Sequence[Mapping[str, Any]],
    fees: Sequence[Mapping[str, Any]],
    cash_flows: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    snapshot = _uuid(snapshot_id, "snapshot_id")
    venue_value = _identifier(venue, "venue", _MAX_VENUE_BYTES)
    sub_account_value = _sub_account(sub_account, "sub_account")
    source_value = _non_empty(source, "source")
    if source_value not in {"venue_api", "drop_copy"}:
        raise RunnerFactContractError("venue ledger source must be venue_api or drop_copy")
    watermark_value = _identifier(watermark, "watermark", _MAX_WATERMARK_BYTES)
    coverage = _timestamp(coverage_from, "coverage_from")
    observed = _timestamp(observed_through, "observed_through")
    if datetime.fromisoformat(coverage.replace("Z", "+00:00")) > datetime.fromisoformat(
        observed.replace("Z", "+00:00")
    ):
        raise RunnerFactContractError("coverage_from must not follow observed_through")
    normalized_balances = [
        {
            "wallet_type": _wallet_type(row.get("wallet_type"), "balances.wallet_type"),
            "sub_account": _sub_account(row.get("sub_account"), "balances.sub_account"),
            "asset": _identifier(row.get("asset"), "balances.asset", _MAX_ASSET_BYTES),
            "currency": _currency(row.get("currency")),
            "total": _decimal(row.get("total"), "balances.total", bounded=True),
            "available": _decimal(row.get("available"), "balances.available", bounded=True),
        }
        for row in balances
    ]
    normalized_positions = [
        {
            "venue_position_id": _identifier(
                row.get("venue_position_id"), "positions.venue_position_id", _MAX_VENUE_ID_BYTES
            ),
            "instrument": _identifier(
                row.get("instrument"), "positions.instrument", _MAX_INSTRUMENT_BYTES
            ),
            "side": _side(row.get("side", "")),
            "quantity": _decimal(row.get("quantity"), "positions.quantity", bounded=True),
            "avg_entry_price": (
                _decimal(row["avg_entry_price"], "positions.avg_entry_price", bounded=True)
                if row.get("avg_entry_price") is not None
                else None
            ),
            "currency": _currency(row.get("currency")),
        }
        for row in positions
    ]
    normalized_fills = [
        {
            "venue_trade_id": _identifier(
                row.get("venue_trade_id"), "fills.venue_trade_id", _MAX_VENUE_ID_BYTES
            ),
            "venue_order_id": _identifier(
                row.get("venue_order_id"), "fills.venue_order_id", _MAX_VENUE_ID_BYTES
            ),
            "instrument": _identifier(
                row.get("instrument"), "fills.instrument", _MAX_INSTRUMENT_BYTES
            ),
            "side": _side(row.get("side", "")),
            "quantity": _decimal(
                row.get("quantity"), "fills.quantity", positive=True, bounded=True
            ),
            "price": _decimal(row.get("price"), "fills.price", bounded=True),
            "fee": _signed_decimal(row.get("fee"), "fills.fee", bounded=True),
            **(
                {"fee_currency": _currency(row["fee_currency"])}
                if row.get("fee_currency") is not None
                else {}
            ),
            "currency": _currency(row.get("currency")),
            "occurred_at": _timestamp(row.get("occurred_at"), "fills.occurred_at"),
        }
        for row in fills
    ]
    normalized_fees = [
        {
            "fee_id": _identifier(row.get("fee_id"), "fees.fee_id", _MAX_VENUE_ID_BYTES),
            "kind": _identifier(row.get("kind"), "fees.kind", _MAX_FEE_KIND_BYTES),
            "currency": _currency(row.get("currency")),
            "amount": _signed_decimal(row.get("amount"), "fees.amount", bounded=True),
            "occurred_at": _timestamp(row.get("occurred_at"), "fees.occurred_at"),
        }
        for row in fees
    ]
    normalized_cash_flows = [_cash_flow(row) for row in cash_flows]

    def balance_key(row: Mapping[str, Any]) -> tuple[str, str, str, str]:
        return (
            str(row["wallet_type"]),
            row["sub_account"] or "",
            str(row["asset"]),
            str(row["currency"]),
        )

    normalized_balances.sort(key=balance_key)
    normalized_positions.sort(
        key=lambda row: (str(row["instrument"]), str(row["side"]), str(row["venue_position_id"]))
    )
    # Fills and fees use chronological keys in the consumer. The wire text
    # alone sorts .001Z before Z within the same second. Cash flows have a
    # separate wire-text ordering contract and keep it below.
    normalized_fills.sort(
        key=lambda row: (
            utc_timestamp_key(str(row["occurred_at"])),
            str(row["instrument"]),
            str(row["venue_trade_id"]),
            str(row["venue_order_id"]),
        )
    )
    normalized_fees.sort(
        key=lambda row: (
            utc_timestamp_key(str(row["occurred_at"])),
            str(row["kind"]),
            str(row["fee_id"]),
        )
    )
    normalized_cash_flows.sort(key=lambda row: (str(row["occurred_at"]), str(row["cash_flow_id"])))
    balance_keys = [balance_key(row) for row in normalized_balances]
    if len(balance_keys) != len(set(balance_keys)):
        raise RunnerFactContractError(
            "balances contains duplicate wallet_type/sub_account/asset/currency"
        )
    _require_unique(normalized_positions, "venue_position_id", "positions")
    fill_keys = [(str(row["instrument"]), str(row["venue_trade_id"])) for row in normalized_fills]
    if len(fill_keys) != len(set(fill_keys)):
        raise RunnerFactContractError("fills contains duplicate instrument/venue_trade_id")
    _require_unique(normalized_fees, "fee_id", "fees")
    _require_unique(normalized_cash_flows, "cash_flow_id", "cash_flows")
    completeness_value = {
        field: _required_bool(completeness.get(field), f"completeness.{field}")
        for field in VENUE_LEDGER_COMPLETENESS_FIELDS
    }
    sections: dict[str, list[dict[str, Any]]] = {
        "balances": normalized_balances,
        "positions": normalized_positions,
        "fills": normalized_fills,
        "fees": normalized_fees,
        "cash_flows": normalized_cash_flows,
    }
    ordered_items: list[tuple[str, dict[str, Any]]] = []
    for label in VENUE_LEDGER_SECTIONS:
        ordered_items.extend((label, row) for row in sections[label])
    chunk_rows: list[dict[str, list[dict[str, Any]]]] = []
    current: dict[str, list[dict[str, Any]]] = {label: [] for label in VENUE_LEDGER_SECTIONS}
    for label, row in ordered_items:
        candidate = {key: list(values) for key, values in current.items()}
        candidate[label].append(row)
        candidate_value = {
            "snapshot_id": snapshot,
            "chunk_index": len(chunk_rows),
            "chunk_count": MAX_VENUE_LEDGER_CHUNKS,
            **candidate,
        }
        item_count = sum(len(values) for values in candidate.values())
        if (
            item_count > MAX_VENUE_LEDGER_ITEMS_PER_CHUNK
            or len(_canonical_json_bytes(candidate_value)) > MAX_VENUE_LEDGER_CHUNK_BYTES
        ):
            if not any(current.values()):
                raise RunnerFactContractError("one venue ledger item exceeds the chunk byte limit")
            chunk_rows.append(current)
            current = {label: [] for label in VENUE_LEDGER_SECTIONS}
            current[label].append(row)
        else:
            current = candidate
    if any(current.values()) or not chunk_rows:
        chunk_rows.append(current)
    if len(chunk_rows) > MAX_VENUE_LEDGER_CHUNKS:
        raise RunnerFactContractError("venue ledger snapshot exceeds 4096 chunks")
    chunk_count = len(chunk_rows)
    chunks: list[dict[str, Any]] = []
    chunk_digests: list[str] = []
    for index, rows in enumerate(chunk_rows):
        canonical_chunk = {
            "snapshot_id": snapshot,
            "chunk_index": index,
            "chunk_count": chunk_count,
            **rows,
        }
        canonical_bytes = _canonical_json_bytes(canonical_chunk)
        if len(canonical_bytes) > MAX_VENUE_LEDGER_CHUNK_BYTES:
            raise RunnerFactContractError("venue ledger chunk exceeds 262144 canonical bytes")
        chunk_digest = _sha256_hex(canonical_bytes)
        chunk_digests.append(chunk_digest)
        chunks.append(
            {
                "kind": "venue_ledger_snapshot_chunk",
                "event_id": str(runner_fact_event_id("venue_chunk", snapshot, index)),
                **canonical_chunk,
                "chunk_digest": chunk_digest,
            }
        )
    counts = {label: len(sections[label]) for label in VENUE_LEDGER_SECTIONS}
    digest_payload = {
        "schema_version": 1,
        "snapshot_id": snapshot,
        "venue": venue_value,
        "sub_account": sub_account_value,
        "source": source_value,
        "watermark": watermark_value,
        "coverage_from": coverage,
        "observed_through": observed,
        "completeness": completeness_value,
        "counts": counts,
        "chunk_count": chunk_count,
        "chunk_digests": chunk_digests,
    }
    manifest = {
        "kind": "venue_ledger_snapshot_manifest",
        "event_id": str(runner_fact_event_id("venue_manifest", snapshot)),
        "snapshot_id": snapshot,
        "venue": venue_value,
        "sub_account": sub_account_value,
        "source": source_value,
        "watermark": watermark_value,
        "coverage_from": coverage,
        "observed_through": observed,
        "completeness": completeness_value,
        "balances_count": counts["balances"],
        "positions_count": counts["positions"],
        "fills_count": counts["fills"],
        "fees_count": counts["fees"],
        "cash_flows_count": counts["cash_flows"],
        "chunk_count": chunk_count,
        "content_digest": _sha256_hex(_canonical_json_bytes(digest_payload)),
    }
    return [manifest, *chunks]


def reconciliation_period_closed(
    *,
    event_id: UUID | str,
    period: str,
    period_started_at: datetime | str,
    closed_at: datetime | str,
    venue_snapshots: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    started = _timestamp(period_started_at, "period_started_at")
    closed = _timestamp(closed_at, "closed_at")
    if datetime.fromisoformat(started.replace("Z", "+00:00")) >= datetime.fromisoformat(
        closed.replace("Z", "+00:00")
    ):
        raise RunnerFactContractError("reconciliation period must have positive duration")
    references = [
        {
            "venue": _identifier(row.get("venue"), "venue_snapshots.venue", _MAX_VENUE_BYTES),
            "snapshot_id": _uuid(row.get("snapshot_id"), "venue_snapshots.snapshot_id"),
        }
        for row in venue_snapshots
    ]
    references.sort(key=lambda row: (str(row["venue"]), str(row["snapshot_id"])))
    _require_unique(references, "venue", "venue_snapshots")
    _require_unique(references, "snapshot_id", "venue_snapshots")
    if not references:
        raise RunnerFactContractError("venue_snapshots must not be empty")
    return {
        "kind": "reconciliation_period_closed",
        "event_id": _uuid(event_id, "event_id"),
        "period": _identifier(period, "period", _MAX_PERIOD_BYTES),
        "period_started_at": started,
        "closed_at": closed,
        "venue_snapshots": references,
    }


def _required_bool(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        raise RunnerFactContractError(f"{field} must be a boolean")
    return value


def _require_unique(rows: Sequence[Mapping[str, Any]], field: str, label: str) -> None:
    values = [str(row[field]) for row in rows]
    if len(values) != len(set(values)):
        raise RunnerFactContractError(f"{label} contains duplicate {field}")


def _wallet_type(value: Any, field: str) -> str:
    if not isinstance(value, str) or _WALLET_TYPE_PATTERN.fullmatch(value) is None:
        raise RunnerFactContractError(f"{field} must be a lowercase wallet token")
    return value


def _sub_account(value: Any, field: str) -> str | None:
    """Return a sub-account name, or None for the venue's main account.

    An empty name is forbidden so that None can sort as the empty string
    without colliding with a real sub-account.
    """
    if value is None:
        return None
    if not isinstance(value, str) or _SUB_ACCOUNT_PATTERN.fullmatch(value) is None:
        raise RunnerFactContractError(f"{field} must be null or a trimmed printable name")
    return value


def _optional_non_empty(value: Any, field: str) -> str | None:
    return None if value is None else _non_empty(value, field)


def _cash_flow_endpoint(value: Any, field: str) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping) or set(value) != {"wallet_type", "sub_account"}:
        raise RunnerFactContractError(f"{field} must hold exactly wallet_type and sub_account")
    return {
        "wallet_type": _wallet_type(value["wallet_type"], f"{field}.wallet_type"),
        "sub_account": _sub_account(value["sub_account"], f"{field}.sub_account"),
    }


def _cash_flow_id(value: Any) -> str:
    return _identifier(value, "cash_flows.cash_flow_id", _MAX_CASH_FLOW_ID_BYTES)


def _cash_flow(row: Mapping[str, Any]) -> dict[str, Any]:
    kind = _non_empty(row.get("kind"), "cash_flows.kind")
    if kind not in VENUE_CASH_FLOW_KINDS:
        raise RunnerFactContractError("cash_flows.kind is not a supported cash flow kind")
    source = _cash_flow_endpoint(row.get("from"), "cash_flows.from")
    target = _cash_flow_endpoint(row.get("to"), "cash_flows.to")
    has_source, has_target = _CASH_FLOW_ENDPOINTS[kind]
    if (source is not None) != has_source:
        raise RunnerFactContractError(
            f"cash_flows.from is {'required' if has_source else 'forbidden'} for {kind}"
        )
    if (target is not None) != has_target:
        raise RunnerFactContractError(
            f"cash_flows.to is {'required' if has_target else 'forbidden'} for {kind}"
        )
    if source is not None and target is not None:
        same_account = source["sub_account"] == target["sub_account"]
        if kind == "internal_transfer" and not same_account:
            raise RunnerFactContractError("internal_transfer must stay in the same sub_account")
        if kind == "sub_account_transfer" and same_account:
            raise RunnerFactContractError("sub_account_transfer must reach a different sub_account")
    counterparty = _optional_non_empty(row.get("counterparty_uid"), "cash_flows.counterparty_uid")
    if (counterparty is not None) != kind.startswith("uid_transfer_"):
        raise RunnerFactContractError("cash_flows.counterparty_uid belongs to uid transfers only")
    destination = row.get("destination")
    if destination is not None:
        if kind != "withdrawal":
            raise RunnerFactContractError("cash_flows.destination belongs to withdrawals only")
        if not isinstance(destination, Mapping) or set(destination) != {
            "address",
            "network",
            "memo",
        }:
            raise RunnerFactContractError(
                "cash_flows.destination must hold exactly address, network and memo"
            )
        destination = {
            "address": _non_empty(destination["address"], "cash_flows.destination.address"),
            "network": _optional_non_empty(
                destination["network"], "cash_flows.destination.network"
            ),
            "memo": _optional_non_empty(destination["memo"], "cash_flows.destination.memo"),
        }
    return {
        "cash_flow_id": _cash_flow_id(row.get("cash_flow_id")),
        "kind": kind,
        "from": source,
        "to": target,
        "counterparty_uid": counterparty,
        "currency": _currency(row.get("currency")),
        "amount": _decimal(row.get("amount"), "cash_flows.amount", positive=True, bounded=True),
        "fee": _decimal(row.get("fee"), "cash_flows.fee", bounded=True),
        "fee_currency": _currency(row.get("fee_currency")),
        "occurred_at": _timestamp(row.get("occurred_at"), "cash_flows.occurred_at"),
        "external_reference": _optional_non_empty(
            row.get("external_reference"), "cash_flows.external_reference"
        ),
        "destination": destination,
    }


@dataclass(frozen=True, slots=True)
class PendingRunnerFactBatch:
    batch_id: UUID
    stream_key: str
    subject: str
    payload: bytes
    attempts: int


@dataclass(frozen=True, slots=True)
class PendingStrategySignal:
    fact_id: UUID
    stream_key: str
    subject: str
    payload: bytes
    attempts: int


@dataclass(frozen=True, slots=True)
class RunnerFactPublicationReceipt:
    batch_id: UUID
    stream_key: str
    subject: str
    source_seq_start: int
    source_seq_end: int
    batch_payload_sha256: str
    broker_stream: str
    broker_sequence: int
    broker_domain: str | None
    duplicate: bool
    publish_attempts: int
    published_at: str


@dataclass(frozen=True, slots=True)
class StrategySignalPublicationReceipt:
    fact_id: UUID
    stream_key: str
    subject: str
    source_sequence: int
    payload_sha256: str
    broker_stream: str
    broker_sequence: int
    broker_domain: str | None
    duplicate: bool
    publish_attempts: int
    published_at: str


@dataclass(frozen=True, slots=True)
class RunnerRuntimeEnvironmentMetricsV1:
    """Stateless filesystem and transport observations for the health projection."""

    artifact_cache_bytes: int = 0
    artifact_activation_bytes: int = 0
    active_artifacts: int = 0
    quarantined_artifacts: int = 0
    transport_authorities: int = 0
    invalid_transport_authorities: int = 0
    next_transport_expiry_seconds: float | None = None

    def __post_init__(self) -> None:
        for field_name in (
            "artifact_cache_bytes",
            "artifact_activation_bytes",
            "active_artifacts",
            "quarantined_artifacts",
            "transport_authorities",
            "invalid_transport_authorities",
        ):
            value = getattr(self, field_name)
            if type(value) is not int or value < 0:
                raise ValueError(f"{field_name} must be a non-negative integer")
        if self.invalid_transport_authorities > self.transport_authorities:
            raise ValueError("invalid transport authority count exceeds total")


@dataclass(frozen=True, slots=True)
class RunnerRuntimeMetricsV1:
    """Operational projection read atomically from the sole RunnerFact store."""

    schema_version: str
    collected_at: str
    database_bytes: int
    wal_bytes: int
    disk_free_bytes: int
    sqlite_quick_check: str
    pending_fact_batches: int
    oldest_pending_fact_age_seconds: float | None
    fact_publish_attempts: int
    published_fact_batches: int
    last_fact_puback_age_seconds: float | None
    desired_deployments: int
    desired_applied_drift: int
    oldest_desired_applied_drift_age_seconds: float | None
    quarantined_deployments: int
    restart_count_total: int
    in_progress_commands: int
    overdue_in_progress_commands: int
    command_outcomes: int
    terminal_command_outcomes: int
    last_command_outcome_age_seconds: float | None
    policy_heads: int
    expired_policy_heads: int
    next_policy_expiry_seconds: float | None
    artifact_cache_bytes: int
    artifact_activation_bytes: int
    active_artifacts: int
    quarantined_artifacts: int
    transport_authorities: int
    invalid_transport_authorities: int
    next_transport_expiry_seconds: float | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class CommandOutcomeCommitResult:
    outcome_id: str
    outcome: str
    durable_disposition: InboundCommandDisposition
    lifecycle_batch_id: UUID | None
    committed: bool


class _OpeningControlContext(threading.local):
    def __init__(self) -> None:
        self.connection: sqlite3.Connection | None = None
        self.scope: tuple | None = None
        self.after_release: list[Callable[[], None]] = []
        self.after_commit: list[Callable[[], None]] = []


def _ledger_authority_copy(authority: RunnerFactAuthority) -> RunnerFactAuthority:
    if (
        not isinstance(authority, RunnerFactAuthority)
        or type(authority.generation) is not int
        or type(authority.capability_version) is not int
    ):
        raise RunnerFactContractError("ledger capture requires an exact typed fact authority")
    return RunnerFactAuthority(
        tenant_id=str(authority.tenant_id),
        trading_mode=str(authority.trading_mode),
        runner_id=UUID(str(authority.runner_id)),
        deployment_instance_id=UUID(str(authority.deployment_instance_id)),
        deployment_spec_id=UUID(str(authority.deployment_spec_id)),
        deployment_spec_digest=str(authority.deployment_spec_digest),
        generation=authority.generation,
        strategy_id=UUID(str(authority.strategy_id)),
        capability_version_id=UUID(str(authority.capability_version_id)),
        capability_version=authority.capability_version,
        capability_manifest_digest=str(authority.capability_manifest_digest),
    )


@dataclass(frozen=True, slots=True, init=False)
class FrozenLedgerCapture:
    authority: RunnerFactAuthority
    account_binding: OkxLedgerAccountBinding
    raw_content_digest: str
    facts_digest: str
    facts_bytes: bytes = dataclass_field(repr=False)
    _owner: OkxLedgerObservationOwner = dataclass_field(repr=False)
    _issuer: object = dataclass_field(repr=False)

    def __init__(self) -> None:
        raise TypeError("ledger captures are frozen by their observation owner")

    @classmethod
    def _freeze(
        cls,
        owner: OkxLedgerObservationOwner,
        authority: RunnerFactAuthority,
        account_binding: OkxLedgerAccountBinding,
        raw_content_digest: str,
        batches: Sequence[Sequence[Mapping[str, Any]]],
    ) -> FrozenLedgerCapture:
        if not (
            isinstance(raw_content_digest, str) and _LOWER_HEX_64.fullmatch(raw_content_digest)
        ):
            raise RunnerFactContractError("ledger raw content digest is invalid")
        frozen = _canonical_json_bytes(batches)
        decoded = json.loads(frozen)
        allowed = {
            "venue_ledger_snapshot_manifest",
            "venue_ledger_snapshot_chunk",
            "RunnerValuationCheckpointFact.v1",
            "reconciliation_period_closed",
        }
        if (
            not isinstance(decoded, list)
            or not decoded
            or any(not isinstance(batch, list) or not batch for batch in decoded)
            or any(
                not isinstance(fact, dict) or fact.get("kind") not in allowed
                for batch in decoded
                for fact in batch
            )
            or decoded[-1][-1].get("kind") != "reconciliation_period_closed"
        ):
            raise RunnerFactContractError(
                "ledger capture requires a closed ledger observation group"
            )
        value = object.__new__(cls)
        for name, item in (
            ("authority", _ledger_authority_copy(authority)),
            ("account_binding", account_binding),
            ("raw_content_digest", raw_content_digest),
            ("facts_digest", _sha256_hex(frozen)),
            ("facts_bytes", frozen),
            ("_owner", owner),
            ("_issuer", owner._capture_issuer),
        ):
            object.__setattr__(value, name, item)
        return value


@dataclass(frozen=True, slots=True)
class StartEquity:
    """The first equity of a started instance, committed together with its start."""

    authority: RunnerFactAuthority
    plan: ObservabilityFactPlan


def _require_binance_capture_emitted(facts: Sequence[Mapping[str, Any]], emitted_at: str) -> None:
    """A batch cannot carry an exchange time later than its own emission."""

    from custos.core.utc_time import utc_timestamp_key

    for fact in facts:
        inventory = fact.get("account_inventory")
        capture = inventory.get("native_capture") if isinstance(inventory, Mapping) else None
        if (
            isinstance(capture, Mapping)
            and capture.get("kind") == "binance_usdm_bracket"
            and utc_timestamp_key(inventory["observations"]["identity"]["source_time"])
            > utc_timestamp_key(emitted_at)
        ):
            raise RunnerFactContractError("the exchange time follows the batch emission")


@dataclass(frozen=True, slots=True)
class _HeldStartFacts:
    authority: RunnerFactAuthority
    identity: RunnerFactIdentity
    facts: tuple[Mapping[str, Any], ...]


# Writes the runner's own state next to a group of facts, inside the group's transaction.
GroupRecord = Callable[[sqlite3.Connection], None]


class RunnerFactOutbox:
    """SQLite-backed sequence allocator, event deduper, and durable outbox."""

    read_only = False

    def __init__(self, path: Path, *, read_only: bool = False) -> None:
        if read_only and (not path.is_absolute() or path.resolve(strict=True) != path):
            raise PlatformFenceError("platform_storage_identity_invalid")
        self.path = path.expanduser().resolve()
        self._opening_control = _OpeningControlContext()
        # stream_key -> facts signed for an instance whose start is not recorded yet.
        # Read and changed only inside a write transaction, which serialises them.
        self._start_held: dict[str, list[_HeldStartFacts]] = {}
        self.read_only = read_only
        if read_only:
            self.platform_storage_snapshot()
            return
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._initialize()
        with self.scoped_connection(write=True) as connection:
            self._history_generation = attach_history_writer(connection)

    def _connect(self) -> sqlite3.Connection:
        if self.read_only:
            from custos.core.offline_sqlite import store_uri

            connection = sqlite3.connect(store_uri(self.path, read_only=True), uri=True, timeout=10)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            return connection
        connection = sqlite3.connect(self.path, timeout=10.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = FULL")
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    @contextmanager
    def scoped_connection(self, *, instance=None, write=False):
        """Reuse only this thread's exact platform control writer, never its commit boundary."""
        control = self._opening_control
        if control.connection is None:
            connection = self._connect()
            try:
                if write:
                    connection.execute("BEGIN IMMEDIATE")
                try:
                    yield connection
                except RunnerPostTradeRiskBreach:
                    connection.commit()
                    raise
                except BaseException:
                    connection.rollback()
                    raise
                else:
                    if write:
                        connection.commit()
            finally:
                connection.close()
            return
        if control.scope is None or (
            instance is not None and _uuid(instance, "instance") != control.scope[2]
        ):
            raise RunnerStateAuthorityError(
                "synchronous writer differs from its current control scope"
            )
        connection = control.connection
        if not write:
            yield connection
            return
        savepoint = "platform_callback_" + uuid4().hex
        connection.execute(f"SAVEPOINT {savepoint}")
        try:
            yield connection
        except RunnerPostTradeRiskBreach:
            connection.execute(f"RELEASE {savepoint}")
            raise
        except BaseException:
            connection.execute(f"ROLLBACK TO {savepoint}")
            connection.execute(f"RELEASE {savepoint}")
            raise
        else:
            connection.execute(f"RELEASE {savepoint}")

    def _initialize(self) -> None:
        with self._connect() as connection:
            schema_table = connection.execute(
                """
                SELECT 1 FROM sqlite_master
                WHERE type = 'table' AND name = 'runner_state_schema'
                """
            ).fetchone()
            if schema_table is not None:
                version_row = connection.execute(
                    "SELECT schema_version FROM runner_state_schema WHERE singleton = 1"
                ).fetchone()
                if version_row is not None and int(version_row[0]) != RUNNER_STATE_SCHEMA_VERSION:
                    raise RunnerStateMigrationError(
                        "runner state database is not the canonical first-production V1; "
                        "recreate the pre-production database"
                    )
            # Read this *before* the schema script runs. Every table below is
            # created with IF NOT EXISTS, so afterwards there is no way left to
            # tell an old database that never had a table from a current one.
            tables_before = {
                str(row[0])
                for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }
            if (
                "runner_store_identity" in tables_before
                and connection.execute(
                    "SELECT 1 FROM runner_store_identity WHERE singleton=1"
                ).fetchone()
            ):
                from custos.core.opening_state_upgrade import upgrade_known_opening_state

                upgrade_known_opening_state(connection, self._validate_platform_storage_contract)
                self._validate_platform_storage_contract(connection)
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS runner_fact_stream (
                    stream_key TEXT PRIMARY KEY,
                    next_sequence INTEGER NOT NULL CHECK (next_sequence > 0),
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runner_fact_atomic_group (
                    group_id TEXT PRIMARY KEY,
                    stream_key TEXT NOT NULL,
                    payload_digest TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runner_fact_seen_event (
                    event_id TEXT PRIMARY KEY,
                    stream_key TEXT NOT NULL,
                    source_sequence INTEGER NOT NULL CHECK (source_sequence > 0),
                    batch_id TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS runner_fact_seen_event_stream_sequence
                    ON runner_fact_seen_event(stream_key, source_sequence);
                CREATE TABLE IF NOT EXISTS runner_fact_outbox (
                    batch_id TEXT PRIMARY KEY,
                    stream_key TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    source_seq_start INTEGER NOT NULL CHECK (source_seq_start > 0),
                    source_seq_end INTEGER NOT NULL CHECK (source_seq_end >= source_seq_start),
                    payload BLOB NOT NULL,
                    created_at TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    UNIQUE(stream_key, source_seq_start, source_seq_end)
                );
                CREATE INDEX IF NOT EXISTS runner_fact_outbox_delivery_order
                    ON runner_fact_outbox(stream_key, source_seq_start);
                CREATE TABLE IF NOT EXISTS runner_fact_last_equity (
                    stream_key TEXT PRIMARY KEY,
                    event_id TEXT NOT NULL,
                    seq INTEGER NOT NULL CHECK (seq > 0),
                    amount TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    observed_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runner_fact_owed_month_close (
                    stream_key TEXT PRIMARY KEY,
                    period TEXT NOT NULL,
                    closed_at TEXT NOT NULL,
                    authority_json TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runner_terminal_valuation_fact (
                    event_id TEXT PRIMARY KEY,
                    stream_key TEXT NOT NULL UNIQUE,
                    batch_id TEXT NOT NULL,
                    seq INTEGER NOT NULL CHECK (seq > 0),
                    fact BLOB NOT NULL,
                    recorded_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runner_fact_stream_seal (
                    stream_key TEXT PRIMARY KEY,
                    terminal_event_id TEXT NOT NULL,
                    sealed_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runner_fact_publication_receipt (
                    batch_id TEXT PRIMARY KEY,
                    stream_key TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    source_seq_start INTEGER NOT NULL CHECK (source_seq_start > 0),
                    source_seq_end INTEGER NOT NULL CHECK (
                        source_seq_end >= source_seq_start
                    ),
                    batch_payload_sha256 TEXT NOT NULL CHECK (
                        length(batch_payload_sha256) = 64
                    ),
                    broker_stream TEXT NOT NULL,
                    broker_sequence INTEGER NOT NULL CHECK (broker_sequence > 0),
                    broker_domain TEXT,
                    duplicate INTEGER NOT NULL CHECK (duplicate IN (0, 1)),
                    publish_attempts INTEGER NOT NULL CHECK (publish_attempts >= 0),
                    published_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS runner_fact_publication_receipt_stream_sequence
                    ON runner_fact_publication_receipt(
                        stream_key, source_seq_start, source_seq_end
                    );
                CREATE TABLE IF NOT EXISTS strategy_signal_stream (
                    stream_key TEXT PRIMARY KEY,
                    next_sequence INTEGER NOT NULL CHECK (next_sequence > 0),
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS strategy_signal_seen (
                    fact_id TEXT PRIMARY KEY,
                    stream_key TEXT NOT NULL,
                    source_sequence INTEGER NOT NULL CHECK (source_sequence > 0),
                    recorded_at TEXT NOT NULL,
                    UNIQUE(stream_key, source_sequence)
                );
                CREATE TABLE IF NOT EXISTS runner_order_identity (
                    deployment_instance_id TEXT NOT NULL,
                    client_order_id TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    order_role TEXT NOT NULL,
                    remembered_at_ns INTEGER NOT NULL,
                    PRIMARY KEY (deployment_instance_id, client_order_id)
                );
                CREATE TABLE IF NOT EXISTS runner_order_identity_release (
                    deployment_instance_id TEXT NOT NULL,
                    client_order_id TEXT NOT NULL,
                    released_at_ns INTEGER NOT NULL,
                    PRIMARY KEY (deployment_instance_id, client_order_id)
                );
                CREATE TABLE IF NOT EXISTS strategy_signal_outbox (
                    fact_id TEXT PRIMARY KEY,
                    stream_key TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    source_sequence INTEGER NOT NULL CHECK (source_sequence > 0),
                    payload BLOB NOT NULL,
                    created_at TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    UNIQUE(stream_key, source_sequence)
                );
                CREATE INDEX IF NOT EXISTS strategy_signal_outbox_delivery_order
                    ON strategy_signal_outbox(stream_key, source_sequence);
                CREATE TABLE IF NOT EXISTS strategy_signal_publication_receipt (
                    fact_id TEXT PRIMARY KEY,
                    stream_key TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    source_sequence INTEGER NOT NULL CHECK (source_sequence > 0),
                    payload_sha256 TEXT NOT NULL CHECK (length(payload_sha256) = 64),
                    broker_stream TEXT NOT NULL,
                    broker_sequence INTEGER NOT NULL CHECK (broker_sequence > 0),
                    broker_domain TEXT,
                    duplicate INTEGER NOT NULL CHECK (duplicate IN (0, 1)),
                    publish_attempts INTEGER NOT NULL CHECK (publish_attempts >= 0),
                    published_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runner_state_schema (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    schema_version INTEGER NOT NULL CHECK (schema_version > 0),
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS desired_deployments (
                    deployment_instance_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    trading_mode TEXT NOT NULL,
                    runner_id TEXT NOT NULL,
                    deployment_spec_id TEXT NOT NULL,
                    deployment_spec_digest TEXT NOT NULL,
                    generation INTEGER NOT NULL CHECK (generation > 0),
                    command_event_id TEXT NOT NULL,
                    exact_subject TEXT NOT NULL,
                    command_fingerprint TEXT NOT NULL,
                    verified_event_bytes_digest TEXT NOT NULL,
                    signer_key_id TEXT NOT NULL,
                    signature_profile TEXT NOT NULL,
                    verification_receipt TEXT NOT NULL,
                    canonical_command TEXT NOT NULL,
                    exact_event_bytes BLOB NOT NULL,
                    desired_status TEXT NOT NULL,
                    quarantine_reason TEXT,
                    updated_at_ns INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runner_opening_gate (
                    deployment_instance_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    trading_mode TEXT NOT NULL,
                    runner_id TEXT NOT NULL,
                    deployment_spec_id TEXT NOT NULL,
                    deployment_spec_digest TEXT NOT NULL,
                    generation INTEGER NOT NULL CHECK (generation > 0),
                    command_fingerprint TEXT NOT NULL,
                    state TEXT NOT NULL CHECK (state IN ('awaiting_release', 'revoked')),
                    updated_at_ns INTEGER NOT NULL,
                    FOREIGN KEY (deployment_instance_id)
                        REFERENCES desired_deployments(deployment_instance_id)
                );
                CREATE TABLE IF NOT EXISTS runner_opening_release_inbox (
                    release_id TEXT PRIMARY KEY,
                    deployment_instance_id TEXT NOT NULL
                        REFERENCES desired_deployments(deployment_instance_id),
                    generation INTEGER NOT NULL CHECK (generation > 0),
                    desired_fingerprint TEXT NOT NULL,
                    exact_subject TEXT NOT NULL,
                    exact_event_bytes BLOB NOT NULL,
                    signed_envelope BLOB NOT NULL,
                    state TEXT NOT NULL CHECK (state IN ('awaiting_observation', 'retired', 'refused')),
                    recorded_at_ns INTEGER NOT NULL,
                    retired_at_ns INTEGER,
                    fact_batch_id TEXT,
                    signed_fact_batch BLOB,
                    CHECK ((state = 'retired') = (retired_at_ns IS NOT NULL)),
                    CHECK ((state = 'refused') = (fact_batch_id IS NOT NULL AND signed_fact_batch IS NOT NULL))
                );
                CREATE UNIQUE INDEX IF NOT EXISTS runner_opening_release_one_pending
                    ON runner_opening_release_inbox(deployment_instance_id)
                    WHERE state = 'awaiting_observation';
                CREATE TABLE IF NOT EXISTS artifact_activation (
                    activation_id TEXT PRIMARY KEY,
                    deployment_instance_id TEXT NOT NULL,
                    deployment_spec_id TEXT NOT NULL,
                    deployment_spec_digest TEXT NOT NULL,
                    generation INTEGER NOT NULL CHECK (generation > 0),
                    artifact_identity_digest TEXT NOT NULL,
                    artifact_authority_digest TEXT NOT NULL,
                    state TEXT NOT NULL CHECK (
                        state IN ('staged', 'active', 'quarantined')
                    ),
                    quarantine_reason TEXT,
                    activated_at_ns INTEGER,
                    updated_at_ns INTEGER NOT NULL,
                    FOREIGN KEY (deployment_instance_id)
                        REFERENCES desired_deployments(deployment_instance_id)
                );
                CREATE TABLE IF NOT EXISTS runner_cap_policy (
                    policy_id TEXT PRIMARY KEY,
                    policy_revision INTEGER NOT NULL CHECK (policy_revision > 0),
                    policy_digest TEXT NOT NULL,
                    tenant_scope TEXT NOT NULL,
                    trading_mode TEXT NOT NULL,
                    runner_id TEXT NOT NULL,
                    previous_policy_id TEXT,
                    previous_policy_revision INTEGER,
                    previous_policy_digest TEXT,
                    settlement_currency TEXT NOT NULL,
                    max_order_notional TEXT NOT NULL,
                    max_notional TEXT NOT NULL,
                    effective_at_ns INTEGER NOT NULL,
                    expires_at_ns INTEGER NOT NULL,
                    policy_status TEXT NOT NULL,
                    signer_key_id TEXT NOT NULL,
                    signature_profile TEXT NOT NULL,
                    exact_subject TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    verified_event_bytes_digest TEXT NOT NULL,
                    exact_event_bytes BLOB NOT NULL,
                    signed_policy BLOB NOT NULL,
                    policy_json TEXT NOT NULL,
                    consumed_at_ns INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runner_cap_policy_head (
                    tenant_scope TEXT NOT NULL,
                    trading_mode TEXT NOT NULL,
                    runner_id TEXT NOT NULL,
                    policy_id TEXT NOT NULL,
                    policy_revision INTEGER NOT NULL CHECK (policy_revision > 0),
                    policy_digest TEXT NOT NULL,
                    updated_at_ns INTEGER NOT NULL,
                    PRIMARY KEY (tenant_scope, trading_mode, runner_id),
                    FOREIGN KEY (policy_id) REFERENCES runner_cap_policy(policy_id)
                );
                CREATE TABLE IF NOT EXISTS runner_risk_latch (
                    tenant_scope TEXT NOT NULL,
                    trading_mode TEXT NOT NULL,
                    runner_id TEXT NOT NULL,
                    policy_id TEXT NOT NULL,
                    reason_code TEXT NOT NULL,
                    source_event_id TEXT NOT NULL,
                    latched_at_ns INTEGER NOT NULL,
                    cleared_at_ns INTEGER,
                    PRIMARY KEY (tenant_scope, trading_mode, runner_id),
                    FOREIGN KEY (policy_id) REFERENCES runner_cap_policy(policy_id)
                );
                CREATE TABLE IF NOT EXISTS runner_breaker_state (
                    deployment_instance_id TEXT PRIMARY KEY,
                    peak_equity TEXT NOT NULL,
                    frozen INTEGER NOT NULL CHECK (frozen IN (0, 1)),
                    reason_code TEXT,
                    frozen_at_ns INTEGER,
                    released_at_ns INTEGER,
                    released_by TEXT,
                    release_reason TEXT,
                    updated_at_ns INTEGER NOT NULL,
                    FOREIGN KEY (deployment_instance_id)
                        REFERENCES desired_deployments(deployment_instance_id)
                );
                CREATE TABLE IF NOT EXISTS applied_deployments (
                    deployment_instance_id TEXT PRIMARY KEY,
                    deployment_spec_id TEXT NOT NULL,
                    deployment_spec_digest TEXT NOT NULL,
                    generation INTEGER NOT NULL CHECK (generation > 0),
                    command_fingerprint TEXT NOT NULL,
                    engine_handle TEXT,
                    observed_status TEXT NOT NULL,
                    restart_count INTEGER NOT NULL DEFAULT 0 CHECK (restart_count >= 0),
                    quarantine_reason TEXT,
                    artifact_activation_id TEXT,
                    artifact_policy_id TEXT,
                    updated_at_ns INTEGER NOT NULL,
                    FOREIGN KEY (deployment_instance_id)
                        REFERENCES desired_deployments(deployment_instance_id),
                    FOREIGN KEY (artifact_activation_id)
                        REFERENCES artifact_activation(activation_id)
                );
                CREATE TABLE IF NOT EXISTS command_outcomes (
                    outcome_id TEXT PRIMARY KEY,
                    delivery_id TEXT NOT NULL,
                    tenant_id TEXT,
                    trading_mode TEXT,
                    runner_id TEXT,
                    deployment_instance_id TEXT,
                    generation INTEGER,
                    command_fingerprint TEXT,
                    exact_subject TEXT NOT NULL,
                    raw_envelope_digest TEXT,
                    outcome TEXT NOT NULL,
                    reason_code TEXT NOT NULL,
                    durable_disposition TEXT NOT NULL CHECK (
                        durable_disposition IN ('ack', 'term')
                    ),
                    lifecycle_batch_id TEXT,
                    recorded_at_ns INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS command_outcomes_instance_generation
                    ON command_outcomes(
                        deployment_instance_id, generation, command_fingerprint
                    );
                CREATE TABLE IF NOT EXISTS runner_last_running_generation (
                    deployment_instance_id TEXT PRIMARY KEY,
                    generation INTEGER NOT NULL CHECK (generation > 0),
                    command_fingerprint TEXT NOT NULL,
                    recorded_at_ns INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runner_stop_terminal (
                    deployment_instance_id TEXT NOT NULL,
                    generation INTEGER NOT NULL CHECK (generation > 0),
                    command_fingerprint TEXT NOT NULL,
                    outcome TEXT NOT NULL CHECK (outcome IN ('applied', 'retry_exhausted')),
                    terminal_event_id TEXT,
                    recorded_at_ns INTEGER NOT NULL,
                    PRIMARY KEY (deployment_instance_id, generation, command_fingerprint)
                );
                CREATE TABLE IF NOT EXISTS runner_stop_pending_reap (
                    deployment_instance_id TEXT PRIMARY KEY,
                    generation INTEGER NOT NULL CHECK (generation > 0),
                    command_fingerprint TEXT NOT NULL,
                    delivery_id TEXT NOT NULL,
                    stop_requested_at TEXT NOT NULL,
                    recorded_at_ns INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS kept_command_unbound_notice (
                    deployment_instance_id TEXT PRIMARY KEY,
                    generation INTEGER NOT NULL CHECK (generation > 0),
                    binding_gap TEXT NOT NULL,
                    noticed_at_ns INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS command_in_progress_lease (
                    deployment_instance_id TEXT PRIMARY KEY,
                    delivery_id TEXT NOT NULL,
                    generation INTEGER NOT NULL CHECK (generation > 0),
                    command_fingerprint TEXT NOT NULL,
                    lease_until_ns INTEGER NOT NULL,
                    restart_count INTEGER NOT NULL DEFAULT 0,
                    last_reason_code TEXT,
                    updated_at_ns INTEGER NOT NULL,
                    FOREIGN KEY (deployment_instance_id)
                        REFERENCES desired_deployments(deployment_instance_id)
                );
                CREATE TABLE IF NOT EXISTS order_reservation (
                    deployment_instance_id TEXT NOT NULL,
                    client_order_id TEXT NOT NULL,
                    policy_id TEXT NOT NULL,
                    reserved_notional TEXT NOT NULL,
                    filled_exposure TEXT NOT NULL,
                    filled_quantity TEXT NOT NULL,
                    state TEXT NOT NULL,
                    updated_at_ns INTEGER NOT NULL,
                    PRIMARY KEY (deployment_instance_id, client_order_id),
                    FOREIGN KEY (deployment_instance_id)
                        REFERENCES desired_deployments(deployment_instance_id),
                    FOREIGN KEY (policy_id) REFERENCES runner_cap_policy(policy_id)
                );
                CREATE TABLE IF NOT EXISTS runner_exposure_checkpoint (
                    policy_id TEXT PRIMARY KEY,
                    open_exposure TEXT NOT NULL,
                    reconstructed_at_ns INTEGER NOT NULL,
                    source_digest TEXT NOT NULL,
                    FOREIGN KEY (policy_id) REFERENCES runner_cap_policy(policy_id)
                );
                CREATE TABLE IF NOT EXISTS runner_position_exposure_lot (
                    deployment_instance_id TEXT NOT NULL,
                    position_id TEXT NOT NULL,
                    client_order_id TEXT NOT NULL,
                    instrument_id TEXT NOT NULL,
                    side TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
                    opened_at_ns INTEGER NOT NULL,
                    PRIMARY KEY (deployment_instance_id, position_id, client_order_id),
                    FOREIGN KEY (deployment_instance_id, client_order_id)
                        REFERENCES order_reservation(deployment_instance_id, client_order_id)
                );
                CREATE INDEX IF NOT EXISTS runner_position_exposure_lot_fifo
                    ON runner_position_exposure_lot(
                        deployment_instance_id, position_id, opened_at_ns, client_order_id
                    );
                CREATE TABLE IF NOT EXISTS runner_order_reservation_event (
                    event_id TEXT PRIMARY KEY,
                    event_kind TEXT NOT NULL,
                    event_fingerprint TEXT NOT NULL,
                    policy_id TEXT NOT NULL,
                    deployment_instance_id TEXT,
                    client_order_id TEXT,
                    outcome_json TEXT NOT NULL,
                    recorded_at_ns INTEGER NOT NULL,
                    FOREIGN KEY (policy_id) REFERENCES runner_cap_policy(policy_id)
                );
                CREATE INDEX IF NOT EXISTS runner_order_reservation_event_scope
                    ON runner_order_reservation_event(
                        policy_id, deployment_instance_id, client_order_id, recorded_at_ns
                    );
                """
            )
            activation_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(artifact_activation)")
            }
            required_activation_columns = {
                "artifact_identity_digest",
                "artifact_authority_digest",
            }
            if not required_activation_columns.issubset(activation_columns):
                raise RunnerStateMigrationError(
                    "runner state database predates the canonical V1 artifact-source shape; "
                    "recreate the pre-production database"
                )
            reservation_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(order_reservation)")
            }
            if "filled_quantity" not in reservation_columns:
                raise RunnerStateMigrationError(
                    "runner state database predates quantity-aware exposure accounting; "
                    "recreate the pre-production database"
                )
            lot_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(runner_position_exposure_lot)")
            }
            if "side" not in lot_columns:
                raise RunnerStateMigrationError(
                    "runner state database predates side-aware position lots; "
                    "recreate the pre-production database"
                )
            if "runner_position_exposure_lot" not in tables_before:
                open_quantity = connection.execute(
                    """
                    SELECT 1 FROM order_reservation
                    WHERE CAST(filled_quantity AS NUMERIC) > 0
                    LIMIT 1
                    """
                ).fetchone()
                if open_quantity is not None:
                    # Nothing can attribute these to a position: the position id
                    # is precisely what the old shape never recorded. Say so now,
                    # rather than at the first real reduce-only fill -- by then
                    # the venue has already executed and the accounting failure
                    # freezes the boundary instead of refusing an order.
                    raise RunnerStateMigrationError(
                        "runner state database predates position lots and still holds filled "
                        "quantity with no position attribution; flatten at the venue, then "
                        "recreate the pre-production database"
                    )
            connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS runner_cap_policy_scope_revision
                ON runner_cap_policy(tenant_scope, trading_mode, runner_id, policy_revision)
                """
            )
            connection.execute(
                """
                INSERT INTO runner_state_schema (singleton, schema_version, updated_at)
                VALUES (1, ?, ?)
                ON CONFLICT(singleton) DO NOTHING
                """,
                (RUNNER_STATE_SCHEMA_VERSION, _utc_now()),
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS runner_store_identity (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    store_id TEXT NOT NULL,
                    schema_revision INTEGER NOT NULL CHECK(schema_revision=1),
                    mutation_seq INTEGER NOT NULL CHECK(
                        typeof(mutation_seq)='integer' AND mutation_seq>=0
                    )
                )"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS platform_process_bindings (
                    owner_id TEXT PRIMARY KEY,
                    registry_id TEXT NOT NULL,
                    process_epoch INTEGER NOT NULL CHECK(
                        typeof(process_epoch)='integer' AND process_epoch>0
                    ),
                    instance_id TEXT NOT NULL,
                    aliases BLOB NOT NULL,
                    context BLOB NOT NULL,
                    adapter_binding BLOB NOT NULL
                )"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS platform_process_heads (
                    instance_id TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL REFERENCES platform_process_bindings(owner_id)
                )"""
            )
            from custos.core.opening_release_state import install as install_opening_release_state

            install_opening_release_state(connection)
            if (
                connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='execution_history_writer'"
                ).fetchone()
                is None
            ):
                install_platform_history(connection)
            for ddl in RUNNER_STATE_EXTENSION_DDL.values():
                connection.execute(ddl)
            if not tables_before:
                connection.execute(
                    "INSERT INTO runner_store_identity VALUES(1,?,1,0)", (str(uuid4()),)
                )
            existing_triggers = {
                row[0]
                for row in connection.execute("SELECT name FROM sqlite_master WHERE type='trigger'")
            }
            for name, statement in platform_counter_triggers().items():
                if name not in existing_triggers:
                    connection.execute(statement)
        os.chmod(self.path, 0o600)

    @staticmethod
    def _validate_platform_storage_contract(
        connection: sqlite3.Connection, *, omitted_opening_tables: frozenset[str] = frozenset()
    ) -> None:
        from custos.core.opening_release_state import OPENING_EXTENSION_DDL, evidence_triggers

        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
            if not row[0].startswith("sqlite_")
        }
        triggers = dict(
            connection.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'")
        )
        expected_tables = (
            PLATFORM_STATE_TABLES | {"runner_store_identity"}
        ) - omitted_opening_tables
        if any(
            OPENING_EXTENSION_MARKERS.get(table) in triggers for table in omitted_opening_tables
        ):
            raise PlatformFenceError("platform_storage_schema_differs")
        if PLATFORM_HISTORY_TABLES & omitted_opening_tables and PLATFORM_HISTORY_MARKER in triggers:
            raise PlatformFenceError("platform_storage_schema_differs")
        if tables != expected_tables or any(
            " ".join(triggers.get(name, "").split()) != " ".join(statement.split())
            for name, statement in (
                platform_counter_triggers(omitted_opening_tables=omitted_opening_tables)
                | evidence_triggers()
            ).items()
        ):
            raise PlatformFenceError("platform_storage_schema_differs")
        for table, ddl in (
            OPENING_EXTENSION_DDL | PLATFORM_HISTORY_DDL | RUNNER_STATE_EXTENSION_DDL
        ).items():
            if table in omitted_opening_tables:
                continue
            (schema,) = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
                (table,),
            ).fetchone()
            if " ".join(schema.split()) != " ".join(ddl.replace("IF NOT EXISTS ", "").split()):
                raise PlatformFenceError("platform_storage_schema_differs")

    def platform_storage_snapshot(self) -> PlatformStorageSnapshot:
        """Read an existing store identity without creating or adopting an old database."""
        with self._platform_storage_read() as (_, snapshot):
            return snapshot

    def _platform_storage_snapshot_on(
        self, connection: sqlite3.Connection, identity: os.stat_result
    ) -> PlatformStorageSnapshot:
        if not stat.S_ISREG(identity.st_mode):
            raise PlatformFenceError("platform_storage_identity_invalid")
        row = connection.execute(
            "SELECT store_id,schema_revision,mutation_seq FROM runner_store_identity "
            "WHERE singleton=1"
        ).fetchone()
        if row is None or row[1] != 1:
            raise PlatformFenceError("platform_storage_identity_missing")
        self._validate_platform_storage_contract(connection)
        return PlatformStorageSnapshot(
            self.path, UUID(row[0]), row[2], (identity.st_dev, identity.st_ino)
        )

    @contextmanager
    def _platform_storage_read(self, *, write: bool = False):
        if write and self.read_only:
            raise PlatformFenceError("platform_storage_unavailable")
        try:
            before = self.path.lstat()
            if not stat.S_ISREG(before.st_mode):
                raise PlatformFenceError("platform_storage_identity_invalid")
            from custos.core.offline_sqlite import store_uri

            connection = sqlite3.connect(store_uri(self.path, read_only=self.read_only), uri=True)
            connection.row_factory = sqlite3.Row
            try:
                connection.execute("PRAGMA foreign_keys=ON")
                connection.execute(
                    "PRAGMA query_only=ON" if self.read_only else "PRAGMA synchronous=FULL"
                )
                connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                snapshot = self._platform_storage_snapshot_on(connection, before)
                yield connection, snapshot
                if write:
                    connection.commit()
            finally:
                connection.close()
            after = self.path.lstat()
            if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
                raise PlatformFenceError("platform_storage_replaced")
        except (OSError, sqlite3.Error, ValueError, TypeError) as error:
            raise PlatformFenceError("platform_storage_unavailable") from error

    async def enqueue(
        self,
        authority: RunnerFactAuthority,
        identity: RunnerFactIdentity,
        facts: Sequence[Mapping[str, Any]],
    ) -> UUID | None:
        return await asyncio.to_thread(self._enqueue, authority, identity, facts)

    async def enqueue_observability(
        self,
        authority: RunnerFactAuthority,
        identity: RunnerFactIdentity,
        facts: ObservabilityFactPlan,
        command_fingerprint: str,
        opening_owner=None,
    ) -> UUID | None:
        return await asyncio.to_thread(
            self._enqueue_observability,
            authority,
            identity,
            facts,
            command_fingerprint,
            opening_owner,
        )

    def _enqueue_observability(
        self, authority, identity, facts, command_fingerprint, opening_owner=None
    ):
        from custos.contracts.crucible_runner_command import CrucibleRunnerDeploymentCommandV1
        from custos.core.opening_observation import ObservabilityFactPlan

        if not isinstance(facts, ObservabilityFactPlan):
            raise RunnerFactContractError("observability requires complete primary/fallback plans")
        plan = facts
        if not isinstance(command_fingerprint, str) or not _LOWER_HEX_64.fullmatch(
            command_fingerprint
        ):
            raise RunnerStateAuthorityError(
                "platform observation requires its exact command fingerprint"
            )
        connection = self._connect()
        guards = ExitStack()
        try:
            connection.execute("BEGIN IMMEDIATE")
            if opening_owner is not None:
                from custos.core.platform_opening_observation import PlatformOpeningObservation

                if (
                    not isinstance(opening_owner, PlatformOpeningObservation)
                    or opening_owner.authority != authority
                    or opening_owner.token.command_fingerprint != command_fingerprint
                ):
                    raise RunnerStateAuthorityError(
                        "released observation has no current host owner"
                    )
                guards.enter_context(opening_owner.hold(opening_owner.process_lease.authority))
            row = connection.execute(
                "SELECT * FROM desired_deployments WHERE deployment_instance_id = ?",
                (str(authority.deployment_instance_id),),
            ).fetchone()
            fields = (
                "tenant_id",
                "trading_mode",
                "runner_id",
                "deployment_instance_id",
                "deployment_spec_id",
                "deployment_spec_digest",
                "generation",
            )
            expected = {
                field: str(getattr(authority, field))
                if isinstance(getattr(authority, field), UUID)
                else getattr(authority, field)
                for field in fields
            }
            if (
                row is None
                or row["command_fingerprint"] != command_fingerprint
                or any(row[field] != value for field, value in expected.items())
            ):
                raise RunnerStateAuthorityError(
                    "observation differs from current durable desired authority"
                )
            try:
                command = CrucibleRunnerDeploymentCommandV1.model_validate_json(
                    row["canonical_command"]
                )
                receipt = CommandVerificationReceipt(**json.loads(row["verification_receipt"]))
                spec = command.to_runtime_spec()
            except (ValueError, TypeError, KeyError) as exc:
                raise RunnerStateAuthorityError("observation durable command is corrupt") from exc
            if (
                command.lifecycle_state not in {"running", "paused"}
                or any(
                    (
                        str(getattr(command, field))
                        if isinstance(getattr(command, field), UUID)
                        else getattr(command, field)
                    )
                    != value
                    for field, value in expected.items()
                )
                or str(spec.strategy_id) != str(authority.strategy_id)
                or receipt.command_fingerprint != command_fingerprint
                or receipt.exact_subject != row["exact_subject"]
                or receipt.verified_event_bytes_sha256
                != _sha256_hex(bytes(row["exact_event_bytes"]))
            ):
                raise RunnerStateAuthorityError(
                    "observation signed desired binding is retired or corrupt"
                )
            for alternative in (plan.primary, plan.fallback):
                for fact in alternative or ():
                    validate_runner_fact_payload(fact)
                    if fact.get("kind") == "equity_snapshot":
                        from custos.core.opening_inventory_contract import (
                            normalize_opening_inventory,
                        )

                        expected_gate = "awaiting_release"
                        if command.lifecycle_state == "running" and opening_owner is not None:
                            from custos.core.opening_release_state import require_permission

                            require_permission(
                                identity, connection, authority, opening_owner.process_lease
                            )
                            expected_gate = "released"
                        if (
                            fact.get("trading_gate") != expected_gate
                            or fact.get("account_inventory", {}).get("scope", {}).get("connector")
                            != spec.connector
                        ):
                            raise RunnerStateAuthorityError(
                                "observation gate or connector differs from its source"
                            )
                        normalize_opening_inventory(
                            fact["account_inventory"],
                            authority=authority,
                            amount=fact["amount"],
                            currency=fact["currency"],
                            observed_at=fact["observed_at"],
                        )
            batch_id = self._enqueue_plan_in_transaction(connection, authority, identity, plan)
            if opening_owner is not None:
                opening_owner.assert_current()
            connection.commit()
            return batch_id
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
            guards.close()

    async def enqueue_group(
        self,
        authority: RunnerFactAuthority,
        identity: RunnerFactIdentity,
        batches: Sequence[Sequence[Mapping[str, Any]]],
        record: GroupRecord | None = None,
    ) -> tuple[UUID, ...]:
        """Persist a complete observation atomically, including its retry identity.

        ``record`` writes what the runner keeps of the observation, in the same transaction.
        """
        return await asyncio.to_thread(self._enqueue_group, authority, identity, batches, record)

    def _enqueue_group(
        self,
        authority: RunnerFactAuthority,
        identity: RunnerFactIdentity,
        batches: Sequence[Sequence[Mapping[str, Any]]],
        record: GroupRecord | None = None,
    ) -> tuple[UUID, ...]:
        if not batches or any(not batch for batch in batches):
            raise RunnerFactContractError("atomic group requires nonempty batches")
        if self.holds_start_facts(authority):
            raise RunnerFactContractError("atomic group waits for the instance's recorded start")
        group_id = _uuid(batches[-1][-1].get("event_id"), "group_id")
        digest = _sha256_hex(_canonical_json_bytes(batches))
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            ids = self._enqueue_group_rows(
                connection, authority, identity, batches, group_id, digest
            )
            if ids:
                if record is not None:
                    record(connection)
                connection.commit()
            else:
                connection.rollback()
            return ids
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _enqueue_group_rows(
        self,
        connection: sqlite3.Connection,
        authority: RunnerFactAuthority,
        identity: RunnerFactIdentity,
        batches: Sequence[Sequence[Mapping[str, Any]]],
        group_id: UUID,
        digest: str,
    ) -> tuple[UUID, ...]:
        existing = connection.execute(
            "SELECT stream_key, payload_digest FROM runner_fact_atomic_group WHERE group_id = ?",
            (group_id,),
        ).fetchone()
        if existing is not None:
            if tuple(existing) != (authority.stream_key, digest):
                raise RunnerFactContractError("atomic group replay conflicts with stored capture")
            return ()
        event_ids = [str(fact.get("event_id")) for batch in batches for fact in batch]
        if len(set(event_ids)) != len(event_ids):
            raise RunnerFactContractError("atomic group contains duplicate event_id")
        for event_id in event_ids:
            if connection.execute(
                "SELECT 1 FROM runner_fact_seen_event WHERE event_id = ?", (event_id,)
            ).fetchone():
                raise RunnerFactContractError("atomic group overlaps previously stored events")
        ids = []
        for batch in batches:
            batch_id = self._enqueue_in_transaction(connection, authority, identity, batch)
            if batch_id is None:
                raise RunnerFactContractError("atomic group overlaps previously stored events")
            ids.append(batch_id)
        connection.execute(
            "INSERT INTO runner_fact_atomic_group VALUES (?, ?, ?)",
            (group_id, authority.stream_key, digest),
        )
        return tuple(ids)

    async def enqueue_ledger_group(
        self,
        authority: RunnerFactAuthority,
        identity: RunnerFactIdentity,
        capture: FrozenLedgerCapture,
        record: GroupRecord | None = None,
    ) -> tuple[UUID, ...]:
        return await asyncio.to_thread(
            self._enqueue_ledger_group, authority, identity, capture, record
        )

    def _enqueue_ledger_group(
        self,
        authority: RunnerFactAuthority,
        identity: RunnerFactIdentity,
        capture: FrozenLedgerCapture,
        record: GroupRecord | None = None,
    ) -> tuple[UUID, ...]:
        if not isinstance(capture, FrozenLedgerCapture):
            raise RunnerFactContractError("ledger group requires a frozen owner capture")
        authority = _ledger_authority_copy(authority)
        owner = capture._owner
        with owner.hold_capture(authority, capture):
            batches = json.loads(capture.facts_bytes)
            group_id = _uuid(batches[-1][-1].get("event_id"), "group_id")
            with self._platform_storage_read(write=True) as (connection, opened):
                current = owner._store.require_ledger_context_on(
                    connection, outbox=self, opened_storage=opened, authority=owner._authority
                )
                owner.require_capture_on(authority, capture, current)
                ids = self._enqueue_group_rows(
                    connection, capture.authority, identity, batches, group_id, capture.facts_digest
                )
                if ids and record is not None:
                    record(connection)
                final = owner._store.require_ledger_context_on(
                    connection, outbox=self, opened_storage=opened, authority=owner._authority
                )
                owner.require_capture_on(authority, capture, final)
            owner.acknowledge_ledger_commit(capture, final.storage.mutation_seq)
            return ids

    def check_replayed_facts_sync(
        self, authority: RunnerFactAuthority, facts: Sequence[Mapping[str, Any]]
    ) -> None:
        """Check previously captured observations before takeover changes exposure.

        Replay skips observations with no original. The normal enqueue still checks
        again under its own transaction, including events received in the meantime.
        """
        if not facts:
            return
        with self.scoped_connection(
            instance=authority.deployment_instance_id, write=True
        ) as connection:
            capture_platform_history(
                connection,
                authority,
                facts,
                process_generation=self._history_generation,
                replay_only=True,
            )

    def enqueue_sync(
        self,
        authority: RunnerFactAuthority,
        identity: RunnerFactIdentity,
        facts: Sequence[Mapping[str, Any]],
    ) -> UUID | None:
        return self._enqueue(authority, identity, facts)

    def _enqueue(
        self,
        authority: RunnerFactAuthority,
        identity: RunnerFactIdentity,
        facts: Sequence[Mapping[str, Any]],
    ) -> UUID | None:
        control = self._opening_control
        if control.connection is not None:
            scope = (
                authority.tenant_id,
                str(authority.runner_id),
                str(authority.deployment_instance_id),
                str(authority.deployment_spec_id),
                authority.deployment_spec_digest,
                authority.generation,
                authority.trading_mode,
            )
            if control.scope != scope:
                raise RunnerStateAuthorityError(
                    "native fact callback differs from its current control scope"
                )
            return self._enqueue_in_transaction(control.connection, authority, identity, facts)
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            batch_id = self._enqueue_in_transaction(connection, authority, identity, facts)
            connection.commit()
            return batch_id
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _require_control_fact_scope(self, authority):
        control = self._opening_control
        if control.connection is not None and control.scope != (
            authority.tenant_id,
            str(authority.runner_id),
            str(authority.deployment_instance_id),
            str(authority.deployment_spec_id),
            authority.deployment_spec_digest,
            authority.generation,
            authority.trading_mode,
        ):
            raise RunnerStateAuthorityError(
                "signed native callback differs from its current control scope"
            )

    def hold_start_facts(self, authority: RunnerFactAuthority) -> None:
        """Keep back everything signed for this instance until its start is recorded.

        A consumer counts an instance as reporting from its first fact of any kind and
        then requires a recent equity from it. The hold lets the start transaction put
        that equity first. It lives in this process: a crash before the start is
        recorded starts the instance over, and nothing held had been acknowledged.
        """

        self._start_held.setdefault(authority.stream_key, [])

    def holds_start_facts(self, authority: RunnerFactAuthority) -> bool:
        return authority.stream_key in self._start_held

    def _release_start_facts(
        self,
        connection: sqlite3.Connection,
        held: Sequence[_HeldStartFacts],
    ) -> None:
        """Sign what was held, in its order, inside the transaction that ends the hold."""

        for batch in held:
            connection.execute("SAVEPOINT held_start_facts")
            try:
                self._enqueue_in_transaction(
                    connection, batch.authority, batch.identity, batch.facts, start=True
                )
            except RunnerFactContractError as error:
                # One fact that cannot be signed must not cost the instance its outcome.
                connection.execute("ROLLBACK TO held_start_facts")
                _log.error(
                    "runner_fact_held_batch_refused",
                    deployment_instance_id=str(batch.authority.deployment_instance_id),
                    kinds=sorted({str(fact.get("kind")) for fact in batch.facts}),
                    error=str(error),
                )
            connection.execute("RELEASE held_start_facts")

    def _enqueue_plan_in_transaction(
        self,
        connection: sqlite3.Connection,
        authority: RunnerFactAuthority,
        identity: RunnerFactIdentity,
        plan: ObservabilityFactPlan,
        *,
        start: bool = False,
    ) -> UUID | None:
        """Enqueue a plan, or its complete alternative when the plan is too large."""

        connection.execute("SAVEPOINT opening_observation_payload")
        try:
            batch_id = self._enqueue_in_transaction(
                connection, authority, identity, plan.primary, start=start
            )
        except RunnerFactPayloadTooLarge:
            connection.execute("ROLLBACK TO opening_observation_payload")
            if plan.fallback is None:
                raise
            batch_id = self._enqueue_in_transaction(
                connection, authority, identity, plan.fallback, start=start
            )
            _log.warning(
                "runner_fact_opening_inventory_budget_exceeded",
                deployment_instance_id=str(authority.deployment_instance_id),
            )
        connection.execute("RELEASE opening_observation_payload")
        return batch_id

    def _enqueue_in_transaction(
        self,
        connection: sqlite3.Connection,
        authority: RunnerFactAuthority,
        identity: RunnerFactIdentity,
        facts: Sequence[Mapping[str, Any]],
        *,
        opening_release_id: str | None = None,
        start: bool = False,
    ) -> UUID | None:
        if not facts:
            return None
        if len(facts) > MAX_FACTS_PER_BATCH:
            raise RunnerFactContractError(f"batch exceeds {MAX_FACTS_PER_BATCH} facts")
        candidates: list[dict[str, Any]] = []
        event_ids: set[str] = set()
        for value in facts:
            fact = dict(value)
            if "seq" in fact:
                raise RunnerFactContractError("fact seq is allocated only by RunnerFactOutbox")
            validate_runner_fact_payload(fact)
            kind = _non_empty(fact.get("kind"), "fact.kind")
            if kind == OPENING_RELEASE_FACT_KIND:
                if (
                    opening_release_id is None
                    or fact.get("release_id") != opening_release_id
                    or len(facts) != 1
                ):
                    raise RunnerFactContractError(
                        "opening release fact requires its exclusive durable transaction"
                    )
                from custos.core.runner_opening_release_fact import (
                    RunnerOpeningReleaseFactV1,
                    opening_release_fact,
                )

                try:
                    RunnerOpeningReleaseFactV1.model_validate(fact)
                except ValueError as error:
                    raise RunnerFactContractError(f"invalid opening decision: {error}") from error
                fact = opening_release_fact(
                    authority=authority,
                    **{
                        name: item
                        for name, item in fact.items()
                        if name not in {"kind", "event_id"}
                    },
                )
                if fact["event_id"] != value.get("event_id"):
                    raise RunnerFactContractError("opening decision event identity is invalid")
            elif kind not in RUNNER_FACT_KIND_PROJECTORS:
                raise RunnerFactContractError(f"unsupported runner fact kind: {kind}")
            fact["kind"] = kind
            if kind == "equity_snapshot":
                from custos.core.opening_inventory_contract import normalize_opening_inventory

                if fact.get("trading_gate") not in {"awaiting_release", "released"}:
                    raise RunnerFactContractError("equity requires a valid trading_gate")
                fact["account_inventory"] = normalize_opening_inventory(
                    fact.get("account_inventory"),
                    amount=fact["amount"],
                    currency=fact["currency"],
                    authority=authority,
                    observed_at=fact["observed_at"],
                )
            event_id = _uuid(fact.get("event_id"), "event_id")
            if event_id in event_ids:
                raise RunnerFactContractError("batch contains duplicate event_id")
            event_ids.add(event_id)
            fact["event_id"] = event_id
            candidates.append(fact)
        _require_terminal_valuation_batch(authority, identity, candidates)
        held = self._start_held.get(authority.stream_key)
        if held is not None and not start:
            held.append(_HeldStartFacts(authority, identity, tuple(candidates)))
            return None
        placeholders = ",".join("?" for _ in event_ids)
        seen = {
            row[0]
            for row in connection.execute(
                f"SELECT event_id FROM runner_fact_seen_event WHERE event_id IN ({placeholders})",
                tuple(event_ids),
            )
        }
        for fact in candidates:
            if fact["kind"] == TERMINAL_VALUATION_KIND and fact["event_id"] in seen:
                self._require_stored_terminal_bytes(connection, fact)
        capture_platform_history(
            connection,
            authority,
            [fact for fact in candidates if fact["event_id"] in seen],
            process_generation=self._history_generation,
            replay_only=True,
        )
        candidates = [fact for fact in candidates if fact["event_id"] not in seen]
        if not candidates:
            return None
        self._require_open_stream(connection, authority, candidates)
        row = connection.execute(
            "SELECT next_sequence FROM runner_fact_stream WHERE stream_key = ?",
            (authority.stream_key,),
        ).fetchone()
        source_seq_start = int(row[0]) if row else 1
        sequenced = [
            {**fact, "seq": source_seq_start + offset} for offset, fact in enumerate(candidates)
        ]
        source_seq_end = source_seq_start + len(sequenced) - 1
        batch_id = uuid4()
        emitted_at = _utc_now()
        _require_binance_capture_emitted(sequenced, emitted_at)
        payload_digest = _sha256_hex(_canonical_json_bytes(sequenced))
        signing_header = runner_fact_signing_header(
            {
                "schema_version": RUNNER_FACT_SCHEMA_VERSION,
                "batch_id": str(batch_id),
                "tenant_id": authority.tenant_id,
                "trading_mode": authority.trading_mode,
                "runner_id": str(authority.runner_id),
                "deployment_instance_id": str(authority.deployment_instance_id),
                "deployment_spec_id": str(authority.deployment_spec_id),
                "deployment_spec_digest": authority.deployment_spec_digest,
                "generation": authority.generation,
                "strategy_id": str(authority.strategy_id),
                "capability_version_id": str(authority.capability_version_id),
                "capability_version": authority.capability_version,
                "capability_manifest_digest": authority.capability_manifest_digest,
                "key_id": identity.key_id,
                "emitted_at": emitted_at,
                "source_seq_start": source_seq_start,
                "source_seq_end": source_seq_end,
                "payload_digest": payload_digest,
            }
        )
        batch = {
            **signing_header,
            "facts": sequenced,
            "signature": identity.sign_batch_payload(_canonical_json_bytes(signing_header)),
        }
        payload = _canonical_json_bytes(batch)
        if len(payload) > MAX_BATCH_BYTES:
            raise RunnerFactPayloadTooLarge(f"batch exceeds {MAX_BATCH_BYTES} bytes")
        connection.execute(
            """
            INSERT INTO runner_fact_outbox (
                batch_id, stream_key, subject, source_seq_start, source_seq_end,
                payload, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(batch_id),
                authority.stream_key,
                authority.subject,
                source_seq_start,
                source_seq_end,
                payload,
                emitted_at,
            ),
        )
        connection.executemany(
            """
            INSERT INTO runner_fact_seen_event (
                event_id, stream_key, source_sequence, batch_id, recorded_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            [
                (
                    fact["event_id"],
                    authority.stream_key,
                    fact["seq"],
                    str(batch_id),
                    emitted_at,
                )
                for fact in sequenced
            ],
        )
        connection.execute(
            """
            INSERT INTO runner_fact_stream (stream_key, next_sequence, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(stream_key) DO UPDATE SET
                next_sequence = excluded.next_sequence,
                updated_at = excluded.updated_at
            """,
            (authority.stream_key, source_seq_end + 1, emitted_at),
        )
        self._record_stream_markers(connection, authority, batch_id, sequenced, emitted_at)
        capture_platform_history(
            connection, authority, sequenced, process_generation=self._history_generation
        )
        return batch_id

    @staticmethod
    def _require_stored_terminal_bytes(
        connection: sqlite3.Connection, fact: Mapping[str, Any]
    ) -> None:
        """A terminal fact already stored may only come back byte for byte."""
        row = connection.execute(
            "SELECT fact FROM runner_terminal_valuation_fact WHERE event_id = ?",
            (fact["event_id"],),
        ).fetchone()
        if row is None:
            raise RunnerFactContractError(
                "terminal valuation event_id was seen without its stored fact bytes"
            )
        stored = {key: value for key, value in json.loads(row[0]).items() if key != "seq"}
        if _canonical_json_bytes(stored) != _canonical_json_bytes(dict(fact)):
            _log.error(
                "runner_fact_terminal_valuation_conflict",
                event_id=fact["event_id"],
            )
            raise RunnerFactContractError(
                "terminal valuation conflicts with the stored fact for the same stop"
            )

    @staticmethod
    def _require_open_stream(
        connection: sqlite3.Connection,
        authority: RunnerFactAuthority,
        facts: Sequence[Mapping[str, Any]],
    ) -> None:
        """After its terminal fact a stream takes nothing but its archive."""
        sealed = connection.execute(
            "SELECT terminal_event_id FROM runner_fact_stream_seal WHERE stream_key = ?",
            (authority.stream_key,),
        ).fetchone()
        if sealed is None:
            return
        refused = [
            str(fact["kind"])
            for fact in facts
            if not (
                fact["kind"] == "RunnerDeploymentLifecycleFact.v1"
                and fact.get("lifecycle_state") == "archived"
            )
        ]
        if refused:
            _log.error(
                "runner_fact_sealed_stream_refused",
                deployment_instance_id=str(authority.deployment_instance_id),
                terminal_event_id=sealed[0],
                kinds=sorted(set(refused)),
            )
            raise RunnerFactContractError(
                "stream is sealed by its terminal valuation; only its archive may follow"
            )

    @staticmethod
    def _record_stream_markers(
        connection: sqlite3.Connection,
        authority: RunnerFactAuthority,
        batch_id: UUID,
        sequenced: Sequence[Mapping[str, Any]],
        recorded_at: str,
    ) -> None:
        """Keep, in the same transaction, what a later stop of this stream must read."""
        for fact in sequenced:
            kind = fact["kind"]
            if kind in {"fill", "execution_fill", "position_closed"}:
                connection.execute(
                    "INSERT INTO runner_opening_trade_events VALUES(?,?,?,?,?)",
                    (
                        fact["event_id"],
                        authority.stream_key,
                        authority.generation,
                        fact["seq"],
                        kind,
                    ),
                )
            if kind == "equity_snapshot":
                connection.execute(
                    """
                    INSERT INTO runner_fact_last_equity (
                        stream_key, event_id, seq, amount, currency, observed_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(stream_key) DO UPDATE SET
                        event_id = excluded.event_id,
                        seq = excluded.seq,
                        amount = excluded.amount,
                        currency = excluded.currency,
                        observed_at = excluded.observed_at
                    WHERE excluded.seq > runner_fact_last_equity.seq
                    """,
                    (
                        authority.stream_key,
                        fact["event_id"],
                        fact["seq"],
                        fact["amount"],
                        fact["currency"],
                        fact["observed_at"],
                    ),
                )
            elif kind == "period_closed":
                connection.execute(
                    """
                    DELETE FROM runner_fact_owed_month_close
                    WHERE stream_key = ? AND period = ?
                    """,
                    (authority.stream_key, fact["period"]),
                )
            elif kind == TERMINAL_VALUATION_KIND:
                connection.execute(
                    """
                    INSERT INTO runner_terminal_valuation_fact (
                        event_id, stream_key, batch_id, seq, fact, recorded_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        fact["event_id"],
                        authority.stream_key,
                        str(batch_id),
                        fact["seq"],
                        _canonical_json_bytes(fact),
                        recorded_at,
                    ),
                )
                connection.execute(
                    """
                    INSERT INTO runner_fact_stream_seal (stream_key, terminal_event_id, sealed_at)
                    VALUES (?, ?, ?)
                    """,
                    (authority.stream_key, fact["event_id"], recorded_at),
                )

    async def owe_month_close(
        self,
        authority: RunnerFactAuthority,
        period: str,
        closed_at: datetime | str,
    ) -> None:
        await asyncio.to_thread(self.owe_month_close_sync, authority, period, closed_at)

    def owe_month_close_sync(
        self,
        authority: RunnerFactAuthority,
        period: str,
        closed_at: datetime | str,
    ) -> None:
        """Record that a month's settlement close is owed for this stream.

        The record outlives the instance: a stop that seals the stream enqueues
        the owed close first, and enqueuing the close itself clears the record.
        """
        month = _settlement_period(period)
        closed = _timestamp(closed_at, "closed_at")
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO runner_fact_owed_month_close (
                    stream_key, period, closed_at, authority_json, recorded_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(stream_key) DO UPDATE SET
                    period = excluded.period,
                    closed_at = excluded.closed_at,
                    authority_json = excluded.authority_json,
                    recorded_at = excluded.recorded_at
                """,
                (
                    authority.stream_key,
                    month,
                    closed,
                    _canonical_json_bytes(_authority_document(authority)).decode(),
                    _utc_now(),
                ),
            )

    async def enqueue_strategy_signal(
        self,
        authority: RunnerFactAuthority,
        identity: RunnerFactIdentity,
        *,
        fact_id: UUID | str,
        instrument: str,
        timeframe: str,
        direction: Literal["long", "short", "flat"],
        occurred_at: datetime | str,
        input_digest: str,
        strategy_version: str,
        trace_id: UUID | str,
        client_order_id: str | None = None,
    ) -> UUID | None:
        return await asyncio.to_thread(
            self.enqueue_strategy_signal_sync,
            authority,
            identity,
            fact_id=fact_id,
            instrument=instrument,
            timeframe=timeframe,
            direction=direction,
            occurred_at=occurred_at,
            input_digest=input_digest,
            strategy_version=strategy_version,
            trace_id=trace_id,
            client_order_id=client_order_id,
        )

    def enqueue_strategy_signal_sync(
        self,
        authority: RunnerFactAuthority,
        identity: RunnerFactIdentity,
        *,
        fact_id: UUID | str,
        instrument: str,
        timeframe: str,
        direction: Literal["long", "short", "flat"],
        occurred_at: datetime | str,
        input_digest: str,
        strategy_version: str,
        trace_id: UUID | str,
        client_order_id: str | None = None,
    ) -> UUID | None:
        canonical_fact_id = UUID(_uuid(fact_id, "fact_id"))
        self._require_control_fact_scope(authority)
        with self.scoped_connection(
            instance=authority.deployment_instance_id, write=True
        ) as connection:
            if (
                connection.execute(
                    "SELECT 1 FROM strategy_signal_seen WHERE fact_id = ?",
                    (str(canonical_fact_id),),
                ).fetchone()
                is not None
            ):
                return None
            row = connection.execute(
                "SELECT next_sequence FROM strategy_signal_stream WHERE stream_key = ?",
                (authority.stream_key,),
            ).fetchone()
            source_sequence = int(row[0]) if row else 1
            fact = signed_strategy_signal_fact(
                authority,
                identity,
                fact_id=canonical_fact_id,
                instrument=instrument,
                timeframe=timeframe,
                direction=direction,
                occurred_at=occurred_at,
                source_sequence=source_sequence,
                input_digest=input_digest,
                strategy_version=strategy_version,
                trace_id=trace_id,
                client_order_id=client_order_id,
            )
            payload = _canonical_json_bytes(fact)
            created_at = _utc_now()
            connection.execute(
                """
                INSERT INTO strategy_signal_outbox (
                    fact_id, stream_key, subject, source_sequence, payload, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    str(canonical_fact_id),
                    authority.stream_key,
                    fact["subject"],
                    source_sequence,
                    payload,
                    created_at,
                ),
            )
            connection.execute(
                """
                INSERT INTO strategy_signal_seen (
                    fact_id, stream_key, source_sequence, recorded_at
                ) VALUES (?, ?, ?, ?)
                """,
                (str(canonical_fact_id), authority.stream_key, source_sequence, created_at),
            )
            connection.execute(
                """
                INSERT INTO strategy_signal_stream (stream_key, next_sequence, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(stream_key) DO UPDATE SET
                    next_sequence = excluded.next_sequence,
                    updated_at = excluded.updated_at
                """,
                (authority.stream_key, source_sequence + 1, created_at),
            )
            return canonical_fact_id

    def load_breaker_state_sync(
        self, deployment_instance_id: UUID | str
    ) -> DurableBreakerState | None:
        """Read the breaker state a restart has to adopt before admitting orders."""
        instance = _uuid(deployment_instance_id, "deployment_instance_id")
        with self.scoped_connection(instance=instance, write=False) as connection:
            row = connection.execute(
                """
                SELECT peak_equity, frozen, reason_code, frozen_at_ns,
                       released_at_ns, released_by, release_reason
                FROM runner_breaker_state
                WHERE deployment_instance_id = ?
                """,
                (instance,),
            ).fetchone()
        if row is None:
            return None
        return DurableBreakerState(
            deployment_instance_id=UUID(instance),
            peak_equity=Decimal(str(row["peak_equity"])),
            frozen=bool(row["frozen"]),
            reason_code=None if row["reason_code"] is None else str(row["reason_code"]),
            frozen_at_ns=None if row["frozen_at_ns"] is None else int(row["frozen_at_ns"]),
            released_at_ns=None if row["released_at_ns"] is None else int(row["released_at_ns"]),
            released_by=None if row["released_by"] is None else str(row["released_by"]),
            release_reason=(None if row["release_reason"] is None else str(row["release_reason"])),
        )

    def record_breaker_state_sync(
        self,
        *,
        deployment_instance_id: UUID | str,
        peak_equity: Decimal,
        frozen: bool,
        reason_code: str | None,
    ) -> None:
        """Write down a trip or a new high-water mark, from the breaker's own callback.

        A freeze keeps the moment it first happened: re-recording a still-frozen
        breaker must not look like a fresh trip, or "how long has this been frozen"
        becomes unanswerable. A trip also clears any earlier release, so the row
        never reads as both frozen and released.
        """
        instance = _uuid(deployment_instance_id, "deployment_instance_id")
        equity = _decimal(peak_equity, "peak_equity")
        recorded_at_ns = time.time_ns()
        frozen_at = recorded_at_ns if frozen else None
        with self.scoped_connection(instance=instance, write=True) as connection:
            connection.execute(
                """
                INSERT INTO runner_breaker_state (
                    deployment_instance_id, peak_equity, frozen, reason_code,
                    frozen_at_ns, released_at_ns, released_by, release_reason, updated_at_ns
                ) VALUES (?, ?, ?, ?, ?, NULL, NULL, NULL, ?)
                ON CONFLICT(deployment_instance_id) DO UPDATE SET
                    peak_equity = excluded.peak_equity,
                    frozen = excluded.frozen,
                    reason_code = CASE
                        WHEN excluded.frozen = 1 AND runner_breaker_state.frozen = 1
                        THEN runner_breaker_state.reason_code
                        ELSE excluded.reason_code
                    END,
                    frozen_at_ns = CASE
                        WHEN excluded.frozen = 1 AND runner_breaker_state.frozen = 1
                        THEN runner_breaker_state.frozen_at_ns
                        ELSE excluded.frozen_at_ns
                    END,
                    released_at_ns = CASE
                        WHEN excluded.frozen = 1 THEN NULL
                        ELSE runner_breaker_state.released_at_ns
                    END,
                    released_by = CASE
                        WHEN excluded.frozen = 1 THEN NULL
                        ELSE runner_breaker_state.released_by
                    END,
                    release_reason = CASE
                        WHEN excluded.frozen = 1 THEN NULL
                        ELSE runner_breaker_state.release_reason
                    END,
                    updated_at_ns = excluded.updated_at_ns
                """,
                (instance, equity, 1 if frozen else 0, reason_code, frozen_at, recorded_at_ns),
            )

    def release_breaker_sync(
        self,
        *,
        deployment_instance_id: UUID | str,
        operator: str,
        reason: str,
    ) -> DurableBreakerState:
        """Lift a freeze, on the record.

        ``operator`` is what the person running the command called themselves. It
        is attribution, not authentication -- the real gate is who can write to this
        state database, which on operator-owned infrastructure is whoever owns the
        machine. Releasing is not a pardon: the next evaluation re-freezes if the
        breach is still there.
        """
        instance = _uuid(deployment_instance_id, "deployment_instance_id")
        who = _non_empty(operator, "operator")
        why = _non_empty(reason, "reason")
        released_at_ns = time.time_ns()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            updated = connection.execute(
                """
                UPDATE runner_breaker_state
                SET frozen = 0, released_at_ns = ?, released_by = ?,
                    release_reason = ?, updated_at_ns = ?
                WHERE deployment_instance_id = ? AND frozen = 1
                """,
                (released_at_ns, who, why, released_at_ns, instance),
            ).rowcount
            if updated != 1:
                raise RunnerStateAuthorityError(
                    f"deployment instance {instance} breaker is not frozen"
                )
        state = self.load_breaker_state_sync(instance)
        if state is None:  # pragma: no cover - the row was just updated in place
            raise RunnerStateAuthorityError("breaker state vanished during release")
        return state

    def remember_order_sync(
        self,
        *,
        deployment_instance_id: str,
        client_order_id: str,
        direction: str,
        order_role: str,
    ) -> None:
        """Record that this deployment instance is the one that placed this order.

        The bridge signs facts only for orders it placed, because a live venue
        stream is account-wide. That answer has to outlive the bridge object: an
        order can still be working when the bridge is rebuilt, and its later
        reports carry no hint of who placed it.
        """
        with self.scoped_connection(instance=deployment_instance_id, write=True) as connection:
            connection.execute(
                """
                INSERT INTO runner_order_identity (
                    deployment_instance_id, client_order_id, direction,
                    order_role, remembered_at_ns
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(deployment_instance_id, client_order_id) DO UPDATE SET
                    direction = excluded.direction,
                    order_role = excluded.order_role,
                    remembered_at_ns = excluded.remembered_at_ns
                """,
                (
                    _non_empty(deployment_instance_id, "deployment_instance_id"),
                    _non_empty(client_order_id, "client_order_id"),
                    _non_empty(direction, "direction"),
                    _non_empty(order_role, "order_role"),
                    time.time_ns(),
                ),
            )

    def recall_orders_sync(self, deployment_instance_id: str) -> dict[str, tuple[str, str]]:
        """Every order this instance placed and has not finished with, by order id."""
        with self.scoped_connection(instance=deployment_instance_id, write=False) as connection:
            rows = connection.execute(
                """
                SELECT client_order_id, direction, order_role
                FROM runner_order_identity
                WHERE deployment_instance_id = ?
                """,
                (_non_empty(deployment_instance_id, "deployment_instance_id"),),
            ).fetchall()
        return {
            str(row["client_order_id"]): (str(row["direction"]), str(row["order_role"]))
            for row in rows
        }

    def forget_order_sync(self, *, deployment_instance_id: str, client_order_id: str) -> None:
        key = (
            _non_empty(deployment_instance_id, "deployment_instance_id"),
            _non_empty(client_order_id, "client_order_id"),
        )
        with self.scoped_connection(instance=deployment_instance_id, write=True) as connection:
            for table in ("runner_order_identity", "runner_order_identity_release"):
                connection.execute(
                    f"DELETE FROM {table} WHERE deployment_instance_id = ? AND client_order_id = ?",
                    key,
                )

    def release_order_sync(
        self,
        *,
        deployment_instance_id: str,
        client_order_id: str,
        released_at_ns: int,
    ) -> None:
        """Record that the venue has finished with this order, without letting go of it.

        A fill can still arrive after the cancel acknowledgement, so the order stays
        attributed until ``prune_released_orders_sync`` removes it. A repeated release
        keeps the first moment, so a later terminal report cannot extend the window.
        """
        if type(released_at_ns) is not int or released_at_ns < 0:
            raise RunnerFactContractError("released_at_ns must be a non-negative integer")
        with self.scoped_connection(instance=deployment_instance_id, write=True) as connection:
            connection.execute(
                """
                INSERT INTO runner_order_identity_release (
                    deployment_instance_id, client_order_id, released_at_ns
                ) VALUES (?, ?, ?)
                ON CONFLICT(deployment_instance_id, client_order_id) DO NOTHING
                """,
                (
                    _non_empty(deployment_instance_id, "deployment_instance_id"),
                    _non_empty(client_order_id, "client_order_id"),
                    released_at_ns,
                ),
            )

    def prune_released_orders_sync(
        self, *, deployment_instance_id: str, released_before_ns: int
    ) -> tuple[str, ...]:
        """Let go of this instance's orders released before the cutoff; return their ids."""
        if type(released_before_ns) is not int:
            raise RunnerFactContractError("released_before_ns must be an integer")
        instance = _non_empty(deployment_instance_id, "deployment_instance_id")
        with self.scoped_connection(instance=instance, write=True) as connection:
            expired = tuple(
                str(row["client_order_id"])
                for row in connection.execute(
                    """
                    SELECT client_order_id FROM runner_order_identity_release
                    WHERE deployment_instance_id = ? AND released_at_ns < ?
                    ORDER BY client_order_id
                    """,
                    (instance, released_before_ns),
                )
            )
            for order in expired:
                for table in ("runner_order_identity", "runner_order_identity_release"):
                    connection.execute(
                        f"DELETE FROM {table} "
                        "WHERE deployment_instance_id = ? AND client_order_id = ?",
                        (instance, order),
                    )
        return expired

    async def pending_counts(self) -> tuple[int, int]:
        """Bound a publication round to the backlog present when it starts."""
        return await asyncio.to_thread(self._pending_counts)

    def _pending_counts(self) -> tuple[int, int]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT (SELECT COUNT(*) FROM runner_fact_outbox), "
                "(SELECT COUNT(*) FROM strategy_signal_outbox)"
            ).fetchone()
        return int(row[0]), int(row[1])

    async def pending(
        self,
        limit: int = 64,
        exclude_streams: Collection[str] | None = None,
    ) -> list[PendingRunnerFactBatch]:
        """Batches waiting to go out, oldest first within each stream.

        ``exclude_streams`` leaves out streams the caller has already found
        blocked this round. Without it a single stream with more than one page of
        backlog fills the window every time and no other stream is ever reached.
        Excluding whole streams, never individual rows, keeps each stream's order
        intact.
        """
        return await asyncio.to_thread(self._pending, limit, tuple(exclude_streams or ()))

    def _pending(
        self, limit: int, exclude_streams: tuple[str, ...] = ()
    ) -> list[PendingRunnerFactBatch]:
        placeholders = ",".join("?" for _ in exclude_streams)
        condition = f"WHERE stream_key NOT IN ({placeholders})" if exclude_streams else ""
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT batch_id, stream_key, subject, payload, attempts
                FROM runner_fact_outbox
                {condition}
                ORDER BY stream_key, source_seq_start
                LIMIT ?
                """,
                (*exclude_streams, limit),
            ).fetchall()
        return [
            PendingRunnerFactBatch(
                batch_id=UUID(row["batch_id"]),
                stream_key=row["stream_key"],
                subject=row["subject"],
                payload=bytes(row["payload"]),
                attempts=int(row["attempts"]),
            )
            for row in rows
        ]

    async def pending_strategy_signals(
        self,
        limit: int = 64,
        exclude_streams: Collection[str] | None = None,
    ) -> list[PendingStrategySignal]:
        """Signals waiting to go out. ``exclude_streams`` as in :meth:`pending`."""
        return await asyncio.to_thread(
            self._pending_strategy_signals, limit, tuple(exclude_streams or ())
        )

    def _pending_strategy_signals(
        self, limit: int, exclude_streams: tuple[str, ...] = ()
    ) -> list[PendingStrategySignal]:
        placeholders = ",".join("?" for _ in exclude_streams)
        condition = f"WHERE stream_key NOT IN ({placeholders})" if exclude_streams else ""
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT fact_id, stream_key, subject, payload, attempts
                FROM strategy_signal_outbox
                {condition}
                ORDER BY stream_key, source_sequence
                LIMIT ?
                """,
                (*exclude_streams, limit),
            ).fetchall()
        return [
            PendingStrategySignal(
                fact_id=UUID(row["fact_id"]),
                stream_key=str(row["stream_key"]),
                subject=str(row["subject"]),
                payload=bytes(row["payload"]),
                attempts=int(row["attempts"]),
            )
            for row in rows
        ]

    async def runtime_metrics(
        self,
        *,
        now: datetime | None = None,
        environment: RunnerRuntimeEnvironmentMetricsV1 | None = None,
    ) -> RunnerRuntimeMetricsV1:
        return await asyncio.to_thread(
            self._runtime_metrics,
            now,
            environment or RunnerRuntimeEnvironmentMetricsV1(),
        )

    def _runtime_metrics(
        self,
        now: datetime | None,
        environment: RunnerRuntimeEnvironmentMetricsV1,
    ) -> RunnerRuntimeMetricsV1:
        observed_at = now or datetime.now(UTC)
        if observed_at.tzinfo is None:
            raise ValueError("runtime metrics clock must be timezone-aware")
        observed_at = observed_at.astimezone(UTC)
        observed_at_ns = int(observed_at.timestamp() * 1_000_000_000)
        drift_predicate = """
            applied.deployment_instance_id IS NULL
            OR applied.generation != desired.generation
            OR applied.command_fingerprint != desired.command_fingerprint
        """

        with self._connect() as connection:
            connection.execute("BEGIN")
            outbox = connection.execute(
                """
                SELECT
                    COUNT(*) AS pending_count,
                    MIN(created_at) AS oldest_created_at,
                    COALESCE(SUM(attempts), 0) AS publish_attempts
                FROM runner_fact_outbox
                """
            ).fetchone()
            publications = connection.execute(
                """
                SELECT
                    COUNT(*) AS published_count,
                    MAX(published_at) AS latest_published_at
                FROM runner_fact_publication_receipt
                """
            ).fetchone()
            deployments = connection.execute(
                f"""
                SELECT
                    COUNT(*) AS desired_count,
                    COALESCE(SUM(CASE WHEN {drift_predicate} THEN 1 ELSE 0 END), 0)
                        AS drift_count,
                    MIN(CASE WHEN {drift_predicate} THEN desired.updated_at_ns END)
                        AS oldest_drift_at_ns,
                    COALESCE(SUM(CASE
                        WHEN desired.desired_status = 'quarantined'
                          OR applied.observed_status = 'quarantined'
                        THEN 1 ELSE 0 END), 0) AS quarantined_count,
                    COALESCE(SUM(applied.restart_count), 0) AS restart_count
                FROM desired_deployments AS desired
                LEFT JOIN applied_deployments AS applied
                    ON applied.deployment_instance_id = desired.deployment_instance_id
                """
            ).fetchone()
            leases = connection.execute(
                """
                SELECT
                    COUNT(*) AS in_progress_count,
                    COALESCE(SUM(CASE WHEN lease_until_ns <= ? THEN 1 ELSE 0 END), 0)
                        AS overdue_count
                FROM command_in_progress_lease
                """,
                (observed_at_ns,),
            ).fetchone()
            outcomes = connection.execute(
                """
                SELECT
                    COUNT(*) AS outcome_count,
                    COALESCE(SUM(CASE WHEN durable_disposition = 'term' THEN 1 ELSE 0 END), 0)
                        AS terminal_count,
                    MAX(recorded_at_ns) AS latest_recorded_at_ns
                FROM command_outcomes
                """
            ).fetchone()
            policies = connection.execute(
                """
                SELECT
                    COUNT(*) AS head_count,
                    COALESCE(SUM(CASE WHEN policy.expires_at_ns <= ? THEN 1 ELSE 0 END), 0)
                        AS expired_count,
                    MIN(policy.expires_at_ns) AS next_expiry_ns
                FROM runner_cap_policy_head AS head
                JOIN runner_cap_policy AS policy ON policy.policy_id = head.policy_id
                """,
                (observed_at_ns,),
            ).fetchone()
            quick_check = connection.execute("PRAGMA quick_check(1)").fetchone()
            connection.rollback()

        oldest_pending = outbox["oldest_created_at"]
        oldest_pending_age = (
            max(
                0.0,
                (
                    observed_at
                    - datetime.fromisoformat(str(oldest_pending).replace("Z", "+00:00")).astimezone(
                        UTC
                    )
                ).total_seconds(),
            )
            if oldest_pending is not None
            else None
        )
        latest_published = publications["latest_published_at"]
        last_puback_age = (
            max(
                0.0,
                (
                    observed_at
                    - datetime.fromisoformat(
                        str(latest_published).replace("Z", "+00:00")
                    ).astimezone(UTC)
                ).total_seconds(),
            )
            if latest_published is not None
            else None
        )

        def age_seconds(value: Any) -> float | None:
            if value is None:
                return None
            return max(0.0, (observed_at_ns - int(value)) / 1_000_000_000)

        next_expiry = policies["next_expiry_ns"]
        return RunnerRuntimeMetricsV1(
            schema_version="alephain.custos.runner-runtime-metrics.v1",
            collected_at=observed_at.isoformat().replace("+00:00", "Z"),
            database_bytes=self.path.stat().st_size,
            wal_bytes=_file_size(self.path.with_name(f"{self.path.name}-wal")),
            disk_free_bytes=shutil.disk_usage(self.path.parent).free,
            sqlite_quick_check=str(quick_check[0]) if quick_check is not None else "missing",
            pending_fact_batches=int(outbox["pending_count"]),
            oldest_pending_fact_age_seconds=oldest_pending_age,
            fact_publish_attempts=int(outbox["publish_attempts"]),
            published_fact_batches=int(publications["published_count"]),
            last_fact_puback_age_seconds=last_puback_age,
            desired_deployments=int(deployments["desired_count"]),
            desired_applied_drift=int(deployments["drift_count"]),
            oldest_desired_applied_drift_age_seconds=age_seconds(deployments["oldest_drift_at_ns"]),
            quarantined_deployments=int(deployments["quarantined_count"]),
            restart_count_total=int(deployments["restart_count"]),
            in_progress_commands=int(leases["in_progress_count"]),
            overdue_in_progress_commands=int(leases["overdue_count"]),
            command_outcomes=int(outcomes["outcome_count"]),
            terminal_command_outcomes=int(outcomes["terminal_count"]),
            last_command_outcome_age_seconds=age_seconds(outcomes["latest_recorded_at_ns"]),
            policy_heads=int(policies["head_count"]),
            expired_policy_heads=int(policies["expired_count"]),
            next_policy_expiry_seconds=(
                (int(next_expiry) - observed_at_ns) / 1_000_000_000
                if next_expiry is not None
                else None
            ),
            artifact_cache_bytes=environment.artifact_cache_bytes,
            artifact_activation_bytes=environment.artifact_activation_bytes,
            active_artifacts=environment.active_artifacts,
            quarantined_artifacts=environment.quarantined_artifacts,
            transport_authorities=environment.transport_authorities,
            invalid_transport_authorities=environment.invalid_transport_authorities,
            next_transport_expiry_seconds=environment.next_transport_expiry_seconds,
        )

    async def commit_puback(
        self,
        batch_id: UUID,
        *,
        broker_stream: str,
        broker_sequence: int,
        broker_domain: str | None,
        duplicate: bool,
    ) -> RunnerFactPublicationReceipt:
        return await asyncio.to_thread(
            self._commit_puback,
            batch_id,
            broker_stream,
            broker_sequence,
            broker_domain,
            duplicate,
        )

    def _commit_puback(
        self,
        batch_id: UUID,
        broker_stream: str,
        broker_sequence: int,
        broker_domain: str | None,
        duplicate: bool,
    ) -> RunnerFactPublicationReceipt:
        if not broker_stream.strip():
            raise RunnerStateDurabilityError("RunnerFact PubAck stream is required")
        if type(broker_sequence) is not int or broker_sequence < 1:
            raise RunnerStateDurabilityError("RunnerFact PubAck sequence must be positive")
        if broker_domain is not None and not broker_domain.strip():
            raise RunnerStateDurabilityError("RunnerFact PubAck domain must be non-empty")
        if not isinstance(duplicate, bool):
            raise RunnerStateDurabilityError("RunnerFact PubAck duplicate flag must be boolean")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT
                    stream_key, subject, source_seq_start, source_seq_end,
                    payload, attempts
                FROM runner_fact_outbox
                WHERE batch_id = ?
                """,
                (str(batch_id),),
            ).fetchone()
            if row is None:
                raise RunnerStateDurabilityError(
                    "RunnerFact PubAck has no matching durable outbox batch"
                )
            published_at = _utc_now()
            receipt = RunnerFactPublicationReceipt(
                batch_id=batch_id,
                stream_key=str(row["stream_key"]),
                subject=str(row["subject"]),
                source_seq_start=int(row["source_seq_start"]),
                source_seq_end=int(row["source_seq_end"]),
                batch_payload_sha256=_sha256_hex(bytes(row["payload"])),
                broker_stream=broker_stream,
                broker_sequence=broker_sequence,
                broker_domain=broker_domain,
                duplicate=duplicate,
                publish_attempts=int(row["attempts"]),
                published_at=published_at,
            )
            connection.execute(
                """
                INSERT INTO runner_fact_publication_receipt (
                    batch_id, stream_key, subject, source_seq_start, source_seq_end,
                    batch_payload_sha256, broker_stream, broker_sequence,
                    broker_domain, duplicate, publish_attempts, published_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(receipt.batch_id),
                    receipt.stream_key,
                    receipt.subject,
                    receipt.source_seq_start,
                    receipt.source_seq_end,
                    receipt.batch_payload_sha256,
                    receipt.broker_stream,
                    receipt.broker_sequence,
                    receipt.broker_domain,
                    int(receipt.duplicate),
                    receipt.publish_attempts,
                    receipt.published_at,
                ),
            )
            deleted = connection.execute(
                "DELETE FROM runner_fact_outbox WHERE batch_id = ?",
                (str(batch_id),),
            )
            if deleted.rowcount != 1:
                raise RunnerStateDurabilityError(
                    "RunnerFact PubAck could not retire its durable outbox batch"
                )
            connection.commit()
            return receipt
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    async def publication_receipt(
        self,
        batch_id: UUID,
    ) -> RunnerFactPublicationReceipt | None:
        return await asyncio.to_thread(self._publication_receipt, batch_id)

    def _publication_receipt(
        self,
        batch_id: UUID,
    ) -> RunnerFactPublicationReceipt | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT *
                FROM runner_fact_publication_receipt
                WHERE batch_id = ?
                """,
                (str(batch_id),),
            ).fetchone()
        if row is None:
            return None
        return RunnerFactPublicationReceipt(
            batch_id=UUID(str(row["batch_id"])),
            stream_key=str(row["stream_key"]),
            subject=str(row["subject"]),
            source_seq_start=int(row["source_seq_start"]),
            source_seq_end=int(row["source_seq_end"]),
            batch_payload_sha256=str(row["batch_payload_sha256"]),
            broker_stream=str(row["broker_stream"]),
            broker_sequence=int(row["broker_sequence"]),
            broker_domain=(str(row["broker_domain"]) if row["broker_domain"] is not None else None),
            duplicate=bool(row["duplicate"]),
            publish_attempts=int(row["publish_attempts"]),
            published_at=str(row["published_at"]),
        )

    async def record_failure(self, batch_id: UUID, error: BaseException) -> None:
        await asyncio.to_thread(self._record_failure, batch_id, type(error).__name__)

    def _record_failure(self, batch_id: UUID, error: str) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE runner_fact_outbox
                SET attempts = attempts + 1, last_error = ?
                WHERE batch_id = ?
                """,
                (error[:2048], str(batch_id)),
            )

    async def commit_strategy_signal_puback(
        self,
        fact_id: UUID,
        *,
        broker_stream: str,
        broker_sequence: int,
        broker_domain: str | None,
        duplicate: bool,
    ) -> StrategySignalPublicationReceipt:
        return await asyncio.to_thread(
            self._commit_strategy_signal_puback,
            fact_id,
            broker_stream,
            broker_sequence,
            broker_domain,
            duplicate,
        )

    def _commit_strategy_signal_puback(
        self,
        fact_id: UUID,
        broker_stream: str,
        broker_sequence: int,
        broker_domain: str | None,
        duplicate: bool,
    ) -> StrategySignalPublicationReceipt:
        if not broker_stream.strip():
            raise RunnerStateDurabilityError("StrategySignal PubAck stream is required")
        if type(broker_sequence) is not int or broker_sequence < 1:
            raise RunnerStateDurabilityError("StrategySignal PubAck sequence must be positive")
        if broker_domain is not None and not broker_domain.strip():
            raise RunnerStateDurabilityError("StrategySignal PubAck domain must be non-empty")
        if not isinstance(duplicate, bool):
            raise RunnerStateDurabilityError("StrategySignal PubAck duplicate flag must be boolean")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT stream_key, subject, source_sequence, payload, attempts
                FROM strategy_signal_outbox WHERE fact_id = ?
                """,
                (str(fact_id),),
            ).fetchone()
            if row is None:
                raise RunnerStateDurabilityError(
                    "StrategySignal PubAck has no matching durable outbox fact"
                )
            receipt = StrategySignalPublicationReceipt(
                fact_id=fact_id,
                stream_key=str(row["stream_key"]),
                subject=str(row["subject"]),
                source_sequence=int(row["source_sequence"]),
                payload_sha256=_sha256_hex(bytes(row["payload"])),
                broker_stream=broker_stream,
                broker_sequence=broker_sequence,
                broker_domain=broker_domain,
                duplicate=duplicate,
                publish_attempts=int(row["attempts"]),
                published_at=_utc_now(),
            )
            connection.execute(
                """
                INSERT INTO strategy_signal_publication_receipt (
                    fact_id, stream_key, subject, source_sequence, payload_sha256,
                    broker_stream, broker_sequence, broker_domain, duplicate,
                    publish_attempts, published_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(receipt.fact_id),
                    receipt.stream_key,
                    receipt.subject,
                    receipt.source_sequence,
                    receipt.payload_sha256,
                    receipt.broker_stream,
                    receipt.broker_sequence,
                    receipt.broker_domain,
                    int(receipt.duplicate),
                    receipt.publish_attempts,
                    receipt.published_at,
                ),
            )
            deleted = connection.execute(
                "DELETE FROM strategy_signal_outbox WHERE fact_id = ?",
                (str(fact_id),),
            )
            if deleted.rowcount != 1:
                raise RunnerStateDurabilityError(
                    "StrategySignal PubAck could not retire its durable outbox fact"
                )
            connection.commit()
            return receipt
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    async def strategy_signal_publication_receipt(
        self,
        fact_id: UUID,
    ) -> StrategySignalPublicationReceipt | None:
        return await asyncio.to_thread(self._strategy_signal_publication_receipt, fact_id)

    def _strategy_signal_publication_receipt(
        self,
        fact_id: UUID,
    ) -> StrategySignalPublicationReceipt | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM strategy_signal_publication_receipt WHERE fact_id = ?",
                (str(fact_id),),
            ).fetchone()
        if row is None:
            return None
        return StrategySignalPublicationReceipt(
            fact_id=UUID(str(row["fact_id"])),
            stream_key=str(row["stream_key"]),
            subject=str(row["subject"]),
            source_sequence=int(row["source_sequence"]),
            payload_sha256=str(row["payload_sha256"]),
            broker_stream=str(row["broker_stream"]),
            broker_sequence=int(row["broker_sequence"]),
            broker_domain=str(row["broker_domain"]) if row["broker_domain"] else None,
            duplicate=bool(row["duplicate"]),
            publish_attempts=int(row["publish_attempts"]),
            published_at=str(row["published_at"]),
        )

    async def record_strategy_signal_failure(
        self,
        fact_id: UUID,
        error: BaseException,
    ) -> None:
        await asyncio.to_thread(
            self._record_strategy_signal_failure,
            fact_id,
            type(error).__name__,
        )

    def _record_strategy_signal_failure(self, fact_id: UUID, error: str) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE strategy_signal_outbox
                SET attempts = attempts + 1, last_error = ?
                WHERE fact_id = ?
                """,
                (error[:2048], str(fact_id)),
            )


@dataclass(frozen=True, slots=True)
class DurableDesiredCommand:
    command: Any
    command_fingerprint: str
    exact_subject: str
    verification_receipt: CommandVerificationReceipt


@dataclass(frozen=True, slots=True)
class DurableDesiredCommandIdentity:
    deployment_instance_id: UUID
    deployment_spec_id: UUID
    deployment_spec_digest: str
    generation: int
    trading_mode: str
    strategy_id: UUID
    lifecycle_state: str


@dataclass(frozen=True, slots=True)
class EngineLifecycleDurableState:
    desired_status: str
    # The generation of the instance's applied row, whichever command it belongs
    # to: lower than the command's own generation while a replacement is pending.
    # The fingerprint, handle, observed status and restart count below belong to
    # the command only when that row is its own.
    applied_generation: int | None
    applied_command_fingerprint: str | None
    engine_handle: str | None
    observed_status: str | None
    restart_count: int
    quarantine_reason: str | None
    # A stop of this exact command is waiting for its node to be reaped.
    stop_reap_pending: bool = False
    # An earlier attempt of this exact command recorded its lease and never committed.
    in_progress_before: bool = False
    # The instance's latest applied command is its last running generation: no
    # pause, archive or stop has been applied since it last ran.
    last_applied_is_running: bool = False


@dataclass(frozen=True, slots=True)
class PendingStopReap:
    """A stop whose node outlived its cancellation; its outcome is not committed."""

    delivery_id: str
    verified: VerifiedRunnerCommand
    stop_requested_at: datetime


_INVALID_PENDING_TEXT = object()


def _pending_stop_text(data: bytes) -> object:
    """Keep a malformed TEXT field local to its row during the startup scan."""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return _INVALID_PENDING_TEXT


@dataclass(frozen=True, slots=True)
class UnreadableRefusalPendingStop:
    """Startup may hold this instance down, never act on its damaged record."""

    deployment_instance_id: UUID


@dataclass(frozen=True, slots=True)
class RefusalPendingStop:
    """A refusal signed as stopped that waits for its instance's node to stop.

    ``stage`` says what the last attempt could not do: stop the node, or sign the
    refusal once the node had stopped. ``attempts`` counts the attempts so far and
    sets the back-off of the next one.
    """

    delivery_id: str
    verified: VerifiedRunnerCommand
    outcome: Literal["retry_exhausted", "conflict"]
    reason_code: str
    stage: Literal["stop", "sign"]
    running_generation: int | None
    running_command_fingerprint: str | None
    attempts: int


@dataclass(frozen=True, slots=True)
class _StopTerminalRequest:
    boundary: EngineStopBoundary
    causes: frozenset[str]


_POLICY_CONFLICT_LATCH = "runner_policy_conflict"
_ORDER_FILL_LATCH = "per-order_fill_cap_exceeded"
_TOTAL_FILL_LATCH = "aggregate_fill_cap_exceeded"
# One row holds a scope's latch. Reasons that stand together are kept in it as one text, so
# that lifting one leaves the other; an earlier release reads any text as latched.
_LATCH_REASON_SEPARATOR = "+"


class RunnerPolicyIdentityDecision(StrEnum):
    NEWER = "newer"
    IDEMPOTENT = "idempotent"
    # Older than the recorded one, so it changes nothing. A late or repeated delivery.
    SUPERSEDED = "superseded"
    # It cannot be reconciled with the recorded one. Orders that add risk stop until a
    # later revision is recorded.
    CONFLICT = "conflict"


@dataclass(frozen=True, slots=True)
class RunnerPolicyCommitResult:
    decision: RunnerPolicyIdentityDecision
    committed: bool
    policy_id: UUID
    policy_digest: str
    # The revision that was current before this one arrived, or None for the first.
    recorded_revision: int | None = None
    # Why a conflicting policy cannot follow the recorded one.
    reason_code: str | None = None


@dataclass(frozen=True, slots=True)
class DurableRunnerSafetyPolicy:
    policy: RunnerAggregateCapPolicyV1
    exact_subject: str
    exact_event_bytes: bytes
    exact_signed_envelope_bytes: bytes
    signature_key_id: str
    fingerprint: str
    verified_event_bytes_sha256: str


@dataclass(frozen=True, slots=True)
class DurableBreakerState:
    """One deployment instance's breaker state as it survives a restart.

    ``peak_equity`` is the drawdown high-water mark; it is durable even when the
    breaker has never tripped, because rebuilding it from the current equity would
    silently re-baseline the drawdown at whatever level the restart happened to
    catch. ``frozen`` is cleared only by an explicit release, which records who
    asked and why.
    """

    deployment_instance_id: UUID
    peak_equity: Decimal
    frozen: bool
    reason_code: str | None
    frozen_at_ns: int | None
    released_at_ns: int | None
    released_by: str | None
    release_reason: str | None


class RunnerStateStore:
    """Command state adapter sharing the one RunnerFact SQLite connection.

    No path or connection factory exists outside ``RunnerFactOutbox``.  Engine
    composition is intentionally deferred; callers provide the already-bound
    RunnerFact authority resolver when constructing this adapter.
    """

    def __init__(
        self,
        *,
        outbox: RunnerFactOutbox,
        identity: RunnerFactIdentity | None,
        tenant_id: str,
        runner_id: UUID,
        authority_resolver: Callable[[VerifiedRunnerCommand], RunnerFactAuthority] | None,
        terminal_valuation: TerminalValuationSettings | None = None,
    ) -> None:
        if not outbox.read_only and (identity is None or authority_resolver is None):
            raise RunnerStateAuthorityError("writable Runner state requires a signing identity")
        self._outbox = outbox
        self._signing_identity = identity
        self._tenant_id = _non_empty(tenant_id, "tenant_id")
        self._runner_id = UUID(_uuid(runner_id, "runner_id"))
        self._authority_resolver = authority_resolver or self._deny_read_only_authority
        # None: the runner's capability does not declare terminal valuation, so a
        # stop commits its lifecycle fact alone, as the consumer expects.
        self._terminal_valuation = terminal_valuation

    @property
    def _identity(self) -> RunnerFactIdentity:
        if self._signing_identity is None:
            raise RunnerStateAuthorityError("read-only Runner state has no signing identity")
        return self._signing_identity

    @staticmethod
    def _deny_read_only_authority(_verified: VerifiedRunnerCommand) -> RunnerFactAuthority:
        raise RunnerStateAuthorityError("read-only Runner state has no command authority")

    @property
    def database_path(self) -> Path:
        return self._outbox.path

    async def record_desired_command(
        self,
        *,
        command: Any,
        command_fingerprint: str,
        verification_receipt: CommandVerificationReceipt,
    ) -> DesiredCommandRecord:
        return await asyncio.to_thread(
            self._record_desired_command,
            command,
            command_fingerprint,
            verification_receipt,
        )

    def _record_desired_command(
        self,
        command: Any,
        command_fingerprint: str,
        verification_receipt: CommandVerificationReceipt,
    ) -> DesiredCommandRecord:
        material = self._validated_command_material(
            command,
            command_fingerprint,
            verification_receipt,
        )
        connection = self._outbox._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            # An unreadable refusal must stop intake before it changes desired
            # generation or classifies a redelivery as a signable stale command.
            self._pending_stop_on(connection, command.deployment_instance_id)
            row = connection.execute(
                "SELECT * FROM desired_deployments WHERE deployment_instance_id = ?",
                (str(command.deployment_instance_id),),
            ).fetchone()
            if row is not None:
                self._require_desired_authority(row, command)
            decision = classify_command_identity(
                current_generation=int(row["generation"]) if row else None,
                current_fingerprint=str(row["command_fingerprint"]) if row else None,
                incoming_generation=command.generation,
                incoming_fingerprint=command_fingerprint,
            )
            if decision is CommandIdentityDecision.NEWER:
                connection.execute(
                    """
                    INSERT INTO desired_deployments (
                        deployment_instance_id, tenant_id, trading_mode, runner_id,
                        deployment_spec_id, deployment_spec_digest, generation,
                        command_event_id, exact_subject, command_fingerprint,
                        verified_event_bytes_digest, signer_key_id, signature_profile,
                        verification_receipt, canonical_command, exact_event_bytes,
                        desired_status, quarantine_reason, updated_at_ns
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                              'recorded', NULL, ?)
                    ON CONFLICT(deployment_instance_id) DO UPDATE SET
                        tenant_id = excluded.tenant_id,
                        trading_mode = excluded.trading_mode,
                        runner_id = excluded.runner_id,
                        deployment_spec_id = excluded.deployment_spec_id,
                        deployment_spec_digest = excluded.deployment_spec_digest,
                        generation = excluded.generation,
                        command_event_id = excluded.command_event_id,
                        exact_subject = excluded.exact_subject,
                        command_fingerprint = excluded.command_fingerprint,
                        verified_event_bytes_digest = excluded.verified_event_bytes_digest,
                        signer_key_id = excluded.signer_key_id,
                        signature_profile = excluded.signature_profile,
                        verification_receipt = excluded.verification_receipt,
                        canonical_command = excluded.canonical_command,
                        exact_event_bytes = excluded.exact_event_bytes,
                        desired_status = 'recorded',
                        quarantine_reason = NULL,
                        updated_at_ns = excluded.updated_at_ns
                    """,
                    (
                        str(command.deployment_instance_id),
                        command.tenant_id,
                        command.trading_mode,
                        str(command.runner_id),
                        str(command.deployment_spec_id),
                        command.deployment_spec_digest,
                        command.generation,
                        material["event_id"],
                        command.verified_subject,
                        command_fingerprint,
                        verification_receipt.verified_event_bytes_sha256,
                        verification_receipt.signature_key_id,
                        verification_receipt.signature_profile,
                        material["verification_receipt"],
                        material["canonical_command"],
                        command.exact_signed_event_bytes,
                        time.time_ns(),
                    ),
                )
                connection.execute(
                    """
                    INSERT INTO runner_opening_gate (
                        deployment_instance_id, tenant_id, trading_mode, runner_id,
                        deployment_spec_id, deployment_spec_digest, generation,
                        command_fingerprint, state, updated_at_ns
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(deployment_instance_id) DO UPDATE SET
                        tenant_id = excluded.tenant_id,
                        trading_mode = excluded.trading_mode,
                        runner_id = excluded.runner_id,
                        deployment_spec_id = excluded.deployment_spec_id,
                        deployment_spec_digest = excluded.deployment_spec_digest,
                        generation = excluded.generation,
                        command_fingerprint = excluded.command_fingerprint,
                        state = excluded.state,
                        updated_at_ns = excluded.updated_at_ns
                    """,
                    (
                        str(command.deployment_instance_id),
                        command.tenant_id,
                        command.trading_mode,
                        str(command.runner_id),
                        str(command.deployment_spec_id),
                        command.deployment_spec_digest,
                        command.generation,
                        command_fingerprint,
                        "awaiting_release" if command.lifecycle_state == "running" else "revoked",
                        time.time_ns(),
                    ),
                )
                connection.execute(
                    "INSERT INTO runner_opening_lifecycle VALUES(?,?,?,?)",
                    (
                        str(command.deployment_instance_id),
                        command.generation,
                        command.lifecycle_state,
                        command_fingerprint,
                    ),
                )
                connection.execute(
                    """
                    UPDATE runner_opening_release_inbox
                    SET state = 'retired', retired_at_ns = ?
                    WHERE deployment_instance_id = ? AND state = 'awaiting_observation'
                    """,
                    (time.time_ns(), str(command.deployment_instance_id)),
                )
            replay_disposition = InboundCommandDisposition.NONE
            if decision in {CommandIdentityDecision.NEWER, CommandIdentityDecision.IDEMPOTENT}:
                remember_platform_history_grant(
                    connection, command, verification_receipt.verified_event_bytes_sha256
                )
            if decision is not CommandIdentityDecision.NEWER:
                # A consumer that was made anew brings every command again that the stream holds.
                # What was decided for one stands, and is not said a second time.
                outcome = connection.execute(
                    """
                    SELECT durable_disposition FROM command_outcomes
                    WHERE deployment_instance_id = ? AND generation = ?
                      AND command_fingerprint = ?
                    ORDER BY recorded_at_ns DESC LIMIT 1
                    """,
                    (
                        str(command.deployment_instance_id),
                        command.generation,
                        command_fingerprint,
                    ),
                ).fetchone()
                if outcome is not None:
                    replay_disposition = InboundCommandDisposition(outcome["durable_disposition"])
                elif decision is CommandIdentityDecision.STALE and (
                    connection.execute(
                        "SELECT 1 FROM runner_opening_lifecycle WHERE instance_id = ? "
                        "AND generation = ? AND command_fingerprint = ?",
                        (
                            str(command.deployment_instance_id),
                            command.generation,
                            command_fingerprint,
                        ),
                    ).fetchone()
                    is not None
                ):
                    # It was the desired command once, and was replaced before it had an outcome.
                    replay_disposition = InboundCommandDisposition.ACK
            connection.commit()
            return DesiredCommandRecord(
                deployment_instance_id=command.deployment_instance_id,
                generation=command.generation,
                command_fingerprint=command_fingerprint,
                decision=decision,
                committed=True,
                replay_disposition=replay_disposition,
            )
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    async def record_opening_release(
        self,
        authenticator: CrucibleRunnerCommandAuthenticator,
        *,
        subject: str,
        signed_envelope: bytes,
    ) -> Literal["recorded", "replayed", "retired"]:
        """Retain a signed release request or its later MODE confirmation."""
        from custos.core.opening_release_state import record_confirmation
        from custos.core.runner_command_intake import VerifiedOpeningConfirmation

        verified = authenticator.verify_opening_control(
            subject=subject, signed_envelope_bytes=signed_envelope
        )
        if isinstance(verified, VerifiedOpeningConfirmation):
            return await asyncio.to_thread(record_confirmation, self, verified, signed_envelope)
        return await asyncio.to_thread(self._record_opening_release, verified, signed_envelope)

    def _record_opening_release(
        self, verified: VerifiedOpeningRelease, signed_envelope: bytes
    ) -> Literal["recorded", "replayed", "retired"]:
        command = verified.command
        connection = self._outbox._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            previous = connection.execute(
                "SELECT * FROM runner_opening_release_inbox WHERE release_id = ?",
                (command.release_id,),
            ).fetchone()
            if previous is not None:
                if (
                    previous["exact_subject"] != verified.exact_subject
                    or bytes(previous["exact_event_bytes"]) != verified.exact_signed_event_bytes
                ):
                    raise RunnerStateAuthorityError(
                        "opening release identity has different signed bytes"
                    )
                if previous["state"] == "retired":
                    connection.commit()
                    return "retired"
                if previous["state"] == "refused":
                    connection.commit()
                    return "replayed"
            desired = self._require_opening_release_desired(connection, verified)
            if previous is not None:
                if previous["desired_fingerprint"] != desired.command_fingerprint:
                    raise RunnerStateDurabilityError(
                        "pending release differs from its durable desired command"
                    )
                connection.commit()
                return "replayed"
            if (
                connection.execute(
                    "SELECT 1 FROM runner_opening_release_inbox "
                    "WHERE deployment_instance_id = ? AND state = 'awaiting_observation'",
                    (command.deployment_instance_id,),
                ).fetchone()
                is not None
            ):
                raise RunnerStateAuthorityError(
                    "another opening release is awaiting its observation"
                )
            connection.execute(
                """
                INSERT INTO runner_opening_release_inbox (
                    release_id, deployment_instance_id, generation, desired_fingerprint,
                    exact_subject, exact_event_bytes, signed_envelope, state, recorded_at_ns
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'awaiting_observation', ?)
                """,
                (
                    command.release_id,
                    command.deployment_instance_id,
                    command.generation,
                    desired.command_fingerprint,
                    verified.exact_subject,
                    verified.exact_signed_event_bytes,
                    signed_envelope,
                    time.time_ns(),
                ),
            )
            connection.commit()
            return "recorded"
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def load_pending_opening_release(
        self,
        deployment_instance_id: UUID,
        authenticator: CrucibleRunnerCommandAuthenticator,
    ) -> VerifiedOpeningRelease | None:
        """Reauthenticate the retained envelope before collecting account evidence."""
        with self._outbox._connect() as connection:
            connection.execute("BEGIN")
            row = connection.execute(
                "SELECT * FROM runner_opening_release_inbox "
                "WHERE deployment_instance_id = ? AND state = 'awaiting_observation'",
                (str(deployment_instance_id),),
            ).fetchone()
            if row is None:
                return None
            verified = authenticator.verify_opening_release(
                subject=row["exact_subject"], signed_envelope_bytes=bytes(row["signed_envelope"])
            )
            if (
                verified.command.release_id != row["release_id"]
                or verified.command.deployment_instance_id != str(deployment_instance_id)
                or verified.command.generation != row["generation"]
                or verified.exact_signed_event_bytes != bytes(row["exact_event_bytes"])
            ):
                raise RunnerStateDurabilityError(
                    "opening release receipt differs from its signed envelope"
                )
            desired = self._require_opening_release_desired(connection, verified)
            if desired.command_fingerprint != row["desired_fingerprint"]:
                raise RunnerStateDurabilityError(
                    "pending release differs from its durable desired command"
                )
            return verified

    async def commit_acknowledged_opening_release(
        self,
        authenticator,
        *,
        release_id,
        process_lease,
        capability_manifest,
        observation,
        observation_owner=None,
    ):
        """Commit the current process's verified opening, signature and permission atomically."""
        from custos.core.opening_release_state import commit_acknowledged

        return await asyncio.to_thread(
            commit_acknowledged,
            self,
            authenticator,
            release_id,
            process_lease,
            capability_manifest,
            observation,
            observation_owner,
        )

    async def rebind_opening_release(
        self, *, process_lease, capability_manifest, observation, observation_owner=None
    ):
        """Rebind successful history after proving account continuity for this signed generation."""
        from custos.core.opening_release_state import rebind

        return await asyncio.to_thread(
            rebind,
            self,
            process_lease,
            capability_manifest,
            observation,
            observation_owner,
        )

    async def load_reported_through(
        self, deployment_instance_id: UUID, generation: int
    ) -> datetime | None:
        """The end of the last ledger period this generation reported, or None."""
        from custos.core.ledger_progress import load_reported_through

        def load() -> datetime | None:
            with self._outbox.scoped_connection(instance=deployment_instance_id) as connection:
                return load_reported_through(connection, deployment_instance_id, generation)

        return await asyncio.to_thread(load)

    def load_wallet_trail_sync(
        self, deployment_instance_id: UUID, account: str
    ) -> WalletTrail | None:
        """Where this deployment's wallet balance was last matched, for the same account."""
        from custos.core.ledger_progress import load_wallet_trail

        with self._outbox.scoped_connection(instance=deployment_instance_id) as connection:
            return load_wallet_trail(connection, deployment_instance_id, account)

    async def remember_first_period_end(
        self, deployment_instance_id: UUID, generation: int, through: datetime
    ) -> None:
        """Keep the first close due until a signed period covers it, even without transfers."""
        from custos.core.ledger_progress import request_wallet_close

        def remember() -> None:
            with self._outbox.scoped_connection(
                instance=deployment_instance_id, write=True
            ) as connection:
                request_wallet_close(connection, deployment_instance_id, generation, through)

        await asyncio.to_thread(remember)

    async def pending_wallet_closes(
        self, deployment_instance_id: UUID, generation: int
    ) -> list[datetime]:
        from custos.core.ledger_progress import pending_wallet_closes

        def load() -> list[datetime]:
            with self._outbox.scoped_connection(instance=deployment_instance_id) as connection:
                return pending_wallet_closes(connection, deployment_instance_id, generation)

        return await asyncio.to_thread(load)

    def advance_wallet_trail_sync(
        self,
        deployment_instance_id: UUID,
        wallet: WalletTrail,
        *,
        close_request: tuple[int, datetime] | None = None,
    ) -> bool:
        """Persist the close with the balance, even if a concurrent read advanced it."""
        from custos.core.ledger_progress import advance_wallet_trail, request_wallet_close

        with self._outbox.scoped_connection(
            instance=deployment_instance_id, write=True
        ) as connection:
            changed = advance_wallet_trail(connection, deployment_instance_id, wallet)
            if close_request is not None:
                request_wallet_close(connection, deployment_instance_id, *close_request)
            return changed

    def load_reduce_only_sync(self, deployment_instance_id: UUID) -> ReduceOnly | None:
        """Why this deployment may only reduce its position now, or None."""
        from custos.core.reduce_only import current

        with self._outbox.scoped_connection(instance=deployment_instance_id) as connection:
            return current(connection, deployment_instance_id)

    async def load_released_generation(self, deployment_instance_id: UUID) -> int | None:
        """The generation this deployment's opening was last released under, or None."""
        from custos.core.opening_release_state import released_generation

        return await asyncio.to_thread(released_generation, self, deployment_instance_id)

    async def load_takeover_books(self, deployment_instance_id: UUID) -> TakeoverBooks:
        """What this deployment last recorded of its orders and its position."""
        from custos.core.takeover_state import load_books

        return await asyncio.to_thread(load_books, self._outbox, deployment_instance_id)

    def remember_engine_strategy_sync(self, deployment_instance_id: UUID, strategy_id: str) -> None:
        """Keep the name the engine gave this deployment's strategy."""
        from custos.core.takeover_state import remember_engine_strategy

        remember_engine_strategy(self._outbox, deployment_instance_id, strategy_id)

    def remember_kept_risk_state_sync(self, deployment_instance_id: UUID) -> None:
        """Keep that a run of this deployment has written its strategy's risk state."""
        from custos.core.takeover_state import remember_kept_risk_state

        remember_kept_risk_state(self._outbox, deployment_instance_id)

    def risk_state_was_kept_sync(self, deployment_instance_id: UUID) -> bool:
        """Whether an earlier run did, so that finding none now means that it is lost."""
        from custos.core.takeover_state import risk_state_was_kept

        return risk_state_was_kept(self._outbox, deployment_instance_id)

    async def has_opening_release_history(self, deployment_instance_id):
        from custos.core.opening_release_state import has_acknowledgement

        return await asyncio.to_thread(has_acknowledgement, self, deployment_instance_id)

    async def commit_refused_opening_release(
        self,
        authenticator: CrucibleRunnerCommandAuthenticator,
        *,
        release_id: UUID,
        capability_manifest: Mapping[str, Any],
        amount: str,
        currency: str,
        observed_at: str,
        inventory: Mapping[str, Any],
        observation_owner=None,
    ) -> tuple[UUID, bytes]:
        """Commit the refusal and its exact RunnerFact batch in one SQLite writer."""
        return await asyncio.to_thread(
            self._commit_refused_opening_release,
            authenticator,
            release_id,
            capability_manifest,
            amount,
            currency,
            observed_at,
            inventory,
            observation_owner,
        )

    def _commit_refused_opening_release(
        self,
        authenticator: CrucibleRunnerCommandAuthenticator,
        release_id: UUID,
        capability_manifest: Mapping[str, Any],
        amount: str,
        currency: str,
        observed_at: str,
        inventory: Mapping[str, Any],
        observation_owner=None,
    ) -> tuple[UUID, bytes]:
        from custos.core.opening_inventory_contract import (
            PapertradeCashCapture,
            PapertradeIdentity,
            normalize_opening_inventory,
            require_opening_inventory_support,
        )
        from custos.core.platform_opening_observation import PlatformOpeningObservation

        lease = None
        with ExitStack() as guards:
            if observation_owner is None:
                connection = guards.enter_context(self._outbox.scoped_connection(write=True))
            else:
                if not isinstance(observation_owner, PlatformOpeningObservation):
                    raise RunnerStateAuthorityError("opening refusal has no current host owner")
                lease = observation_owner.process_lease
                connection = guards.enter_context(
                    self.opening_control_action(
                        lease.authority, observation_owner=observation_owner
                    )
                )
                guards.enter_context(lease.dispatch_control(connection))
            row = connection.execute(
                "SELECT * FROM runner_opening_release_inbox WHERE release_id = ?",
                (str(release_id),),
            ).fetchone()
            if row is None or row["state"] == "retired":
                raise RunnerStateAuthorityError("opening release is absent or retired")
            verified = authenticator.verify_opening_release(
                subject=row["exact_subject"], signed_envelope_bytes=bytes(row["signed_envelope"])
            )
            command = verified.command
            if command.release_id != str(release_id) or verified.exact_signed_event_bytes != bytes(
                row["exact_event_bytes"]
            ):
                raise RunnerStateDurabilityError(
                    "opening release receipt differs from its signed envelope"
                )
            if row["state"] == "refused":
                return UUID(row["fact_batch_id"]), bytes(row["signed_fact_batch"])
            desired = self._require_opening_release_desired(connection, verified)
            if row["desired_fingerprint"] != desired.command_fingerprint:
                raise RunnerStateDurabilityError(
                    "opening release differs from its durable desired command"
                )
            authority = self._authority_resolver(
                VerifiedRunnerCommand(
                    desired.command,
                    desired.command_fingerprint,
                    desired.verification_receipt,
                )
            )
            if (
                _sha256_hex(_canonical_json_bytes(capability_manifest))
                != authority.capability_manifest_digest
                or capability_manifest.get("fact_kind_projectors", {}).get(
                    OPENING_RELEASE_FACT_KIND
                )
                != "risk"
                or capability_manifest.get("runner_fact_contracts", {})
                .get("risk", {})
                .get("opening_release")
                != "v1"
            ):
                raise RunnerStateAuthorityError("opening release fact capability is not registered")
            amount = _signed_decimal(amount, "opening release amount", bounded=True)
            if (
                currency != command.currency
                or Decimal(amount) < 0
                or utc_timestamp_key(observed_at) < utc_timestamp_key(command.issued_at)
            ):
                raise RunnerStateAuthorityError(
                    "opening release observation differs from the command boundary"
                )
            checked = normalize_opening_inventory(
                inventory,
                amount=amount,
                currency=currency,
                authority=authority,
                observed_at=observed_at,
            )
            if isinstance(command.account_identity, PapertradeIdentity):
                capture = checked["native_capture"]
                if (
                    lease is None
                    or observation_owner.authority != authority
                    or observation_owner.token.command_fingerprint != desired.command_fingerprint
                    or not isinstance(capture, dict)
                    or capture.get("kind") != "papertrade_flat"
                    or checked["equity_binding"]["status"] != "coherent"
                ):
                    raise RunnerStateAuthorityError(
                        "Papertrade opening refusal lacks its held cash proof"
                    )
                require_opening_inventory_support(checked, capability_manifest)
                observation_owner.require_inventory(checked)
                lease.require_observed_account(checked)
                PapertradeCashCapture.model_validate(capture).require_fresh(now=time.time())
            observations = checked["observations"]
            if (
                not checked["inventory_complete"]
                or observations["positions"]["rows"]
                or observations["ordinary_orders"]["rows"]
            ):
                reason = "inventory_unproven"
            elif observations["identity"]["rows"] != [
                command.account_identity.model_dump(mode="json")
            ]:
                reason = "account_mismatch"
            else:
                if command.matches_opening_equity(Decimal(amount)):
                    raise RunnerOpeningReleaseAwaitingAcknowledgement(
                        "opening release observation is not a refusal"
                    )
                reason = "balance_mismatch"
            event = json.loads(verified.exact_signed_event_bytes)
            from custos.core.runner_opening_release_fact import opening_release_fact

            fact = opening_release_fact(
                authority=authority,
                release_id=command.release_id,
                release_command_event_id=event["event_id"],
                basis_version_digest=command.basis_version_digest,
                outcome="refused",
                reason=reason,
                amount=amount,
                currency=currency,
                observed_at=observed_at,
                account_inventory=checked,
            )
            batch_id = self._outbox._enqueue_in_transaction(
                connection,
                authority,
                self._identity,
                [fact],
                opening_release_id=command.release_id,
            )
            if batch_id is None:
                raise RunnerStateDurabilityError("opening refusal lost its signed batch")
            queued = connection.execute(
                "SELECT payload FROM runner_fact_outbox WHERE batch_id = ?", (str(batch_id),)
            ).fetchone()
            if queued is None:
                raise RunnerStateDurabilityError("opening refusal lost its pending outbox payload")
            payload = bytes(queued["payload"])
            connection.execute(
                "UPDATE runner_opening_release_inbox SET state = 'refused', fact_batch_id = ?, signed_fact_batch = ? "
                "WHERE release_id = ? AND state = 'awaiting_observation'",
                (str(batch_id), payload, command.release_id),
            )
            return batch_id, payload

    def _require_opening_release_desired(
        self, connection: sqlite3.Connection, verified: VerifiedOpeningRelease
    ) -> DurableDesiredCommand:
        instance = UUID(verified.command.deployment_instance_id)
        if connection.execute(
            "SELECT 1 FROM runner_opening_acknowledgements WHERE instance_id=?", (str(instance),)
        ).fetchone():
            raise RunnerStateAuthorityError(
                "successful opening history requires continuity rather than a new cash opening"
            )
        row = connection.execute(
            "SELECT * FROM desired_deployments WHERE deployment_instance_id = ?", (str(instance),)
        ).fetchone()
        if row is None:
            raise RunnerStateAuthorityError("opening release has no durable desired command")
        desired = self._decode_durable_desired_command(row, instance)
        try:
            verified.command.require_current_desired(desired.command)
        except ValueError as error:
            raise RunnerStateAuthorityError(str(error)) from error
        authority = EngineLifecycleAuthority.from_verified_command(
            VerifiedRunnerCommand(
                desired.command, desired.command_fingerprint, desired.verification_receipt
            )
        )
        if self._opening_gate_state(connection, authority) != "awaiting_release":
            raise RunnerStateAuthorityError("opening release requires the current closed gate")
        return desired

    def load_opening_gate_state_sync(
        self, authority: EngineLifecycleAuthority, process_lease=None
    ) -> str:
        """Read only a gate bound to the current durable signed desired command.

        Successful history alone does not authorize a process. A released result
        requires the exact current held lease; a reader without it sees closed.
        """
        if process_lease is not None:
            process_lease.assert_current()
        with self._outbox._connect() as connection:
            connection.execute("BEGIN")
            return self._opening_gate_state(connection, authority, process_lease)

    @contextmanager
    def opening_control_action(
        self,
        authority: EngineLifecycleAuthority,
        *,
        observation_owner=None,
        order_gate: bool = False,
    ):
        """Serialize an outbound action with durable desired-command retirement.

        ``order_gate`` is passed by the order gate alone. It judges the node itself, as
        its first step inside the same transaction, with :meth:`_order_gate_verdict`;
        that judgement is the strict one plus the window a later command for the same
        spec leaves open, so the strict check is not repeated here."""
        control = self._outbox._opening_control
        if order_gate and observation_owner is not None:
            raise RunnerStateAuthorityError("an order action carries no opening observation")
        if control.connection is not None:
            if observation_owner is not None:
                raise RunnerStateAuthorityError(
                    "opening observation requires its outer commit owner"
                )
            # Native cancellation publishes callbacks synchronously. A callback
            # must recheck authority using this same transaction, not wait for
            # its own thread's outer SQLite writer lock.
            if not order_gate:
                self._opening_gate_state(control.connection, authority)
            yield control.connection
            return
        with self._platform_control_writer(
            authority, commit_risk_breach=observation_owner is None
        ) as connection:
            if not order_gate:
                self._opening_gate_state(connection, authority)
            with (
                observation_owner.hold(authority)
                if observation_owner is not None
                else nullcontext()
            ):
                yield connection
                if observation_owner is not None:
                    observation_owner.assert_current()

    @contextmanager
    def _platform_control_writer(self, authority, *, commit_risk_breach=True):
        control = self._outbox._opening_control
        if control.connection is not None:
            raise RunnerStateAuthorityError("platform control requires its own outer writer")
        connection = self._outbox._connect()
        control.connection = connection
        control.scope = (
            self._tenant_id,
            str(self._runner_id),
            str(authority.deployment_instance_id),
            str(authority.deployment_spec_id),
            authority.deployment_spec_digest,
            authority.generation,
            authority.trading_mode,
        )
        control.after_release = []
        control.after_commit = []
        committed = False
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
            committed = True
        except RunnerPostTradeRiskBreach:
            if commit_risk_breach:
                connection.commit()
            else:
                connection.rollback()
            raise
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()
            callbacks = control.after_release
            committed_callbacks = control.after_commit
            control.connection = None
            control.scope = None
            control.after_release = []
            control.after_commit = []
            if committed:
                for callback in committed_callbacks:
                    callback()
            for callback in callbacks:
                callback()

    def defer_ledger_control_retirement(self, callback: Callable[[], None]) -> bool:
        """Defer cleanup only while this thread still owns a control transaction."""
        control = self._outbox._opening_control
        if control.connection is None:
            return False
        try:
            active = control.connection.in_transaction
        except sqlite3.ProgrammingError:
            return False
        if not active:
            return False
        control.after_release.append(callback)
        return True

    def defer_opening_control_callback(self, callback: Callable[[], None]) -> bool:
        """Keep refusal signing outside every reentrant native control action."""
        control = self._outbox._opening_control
        if control.connection is None:
            return False
        control.after_release.append(callback)
        return True

    def defer_opening_dispatch_until_commit(
        self, authority: EngineLifecycleAuthority, callback: Callable[[], None]
    ) -> None:
        control = self._outbox._opening_control
        with self._outbox.scoped_connection(
            instance=authority.deployment_instance_id
        ) as connection:
            if connection is not control.connection or not connection.in_transaction:
                raise RunnerStateAuthorityError("dispatch requires a pending signed transaction")
            self._opening_gate_state(connection, authority)
            control.after_commit.append(callback)

    def _opening_gate_state(
        self,
        connection: sqlite3.Connection,
        authority: EngineLifecycleAuthority,
        process_lease=None,
    ) -> str:
        desired = connection.execute(
            "SELECT * FROM desired_deployments WHERE deployment_instance_id = ?",
            (str(authority.deployment_instance_id),),
        ).fetchone()
        gate = connection.execute(
            "SELECT * FROM runner_opening_gate WHERE deployment_instance_id = ?",
            (str(authority.deployment_instance_id),),
        ).fetchone()
        if desired is None or gate is None:
            raise RunnerStateDurabilityError("opening gate or signed desired command is missing")
        expected = {
            "deployment_instance_id": str(authority.deployment_instance_id),
            "tenant_id": self._tenant_id,
            "trading_mode": authority.trading_mode,
            "runner_id": str(self._runner_id),
            "deployment_spec_id": str(authority.deployment_spec_id),
            "deployment_spec_digest": authority.deployment_spec_digest,
            "generation": authority.generation,
        }
        if any(desired[key] != value or gate[key] != value for key, value in expected.items()):
            raise OpeningGateGenerationDiffers("opening gate differs from current signed authority")
        if gate["command_fingerprint"] != desired["command_fingerprint"]:
            raise RunnerStateAuthorityError("opening gate differs from current command fingerprint")
        document = json.loads(desired["canonical_command"])
        expected_state = (
            "awaiting_release" if document["lifecycle_state"] == "running" else "revoked"
        )
        if gate["state"] != expected_state or desired["desired_status"] not in {
            "recorded",
            "applied",
        }:
            raise RunnerStateDurabilityError("opening gate state or desired command is invalid")
        if expected_state == "awaiting_release" and process_lease is not None:
            from custos.core.opening_release_state import require_permission

            if connection.execute(
                "SELECT 1 FROM runner_opening_permissions WHERE instance_id=? AND generation=? AND owner_id=? AND process_epoch=?",
                (
                    str(authority.deployment_instance_id),
                    authority.generation,
                    str(process_lease.owner_id),
                    process_lease.process_epoch,
                ),
            ).fetchone():
                require_permission(self._identity, connection, authority, process_lease)
                return "released"
        return str(gate["state"])

    def _order_gate_verdict(
        self,
        connection: sqlite3.Connection,
        authority: EngineLifecycleAuthority,
        process_lease=None,
    ) -> str:
        """What the order gate may let a node send, judged inside its control transaction.

        The strict gate state comes first and is returned as it is. Only when the gate
        and desired command have moved to another generation does this look further: a
        node holding its own process lease, whose deployment spec a later signed command
        kept, may still cancel and reduce until that command takes effect. Whether it was
        ever released on its own generation decides between the two retiring verdicts.
        Anything that cannot be proven is the refusal the strict check raised.
        """
        try:
            return self._opening_gate_state(connection, authority, process_lease)
        except OpeningGateGenerationDiffers:
            if process_lease is None or process_lease.authority != authority:
                raise
            if process_lease.context.spec.get("connector") == "papertrade":
                # Papertrade drains a signed stop through its own bounded path.
                raise
            fingerprint = self._require_retiring_successor(connection, authority)
            from custos.core.opening_release_state import node_permission_is_valid

            if node_permission_is_valid(
                self._identity, connection, authority, process_lease, fingerprint
            ):
                return "superseded_released"
            return "superseded_unreleased"

    def _require_retiring_successor(
        self, connection: sqlite3.Connection, original: EngineLifecycleAuthority
    ) -> str:
        """Prove that a later command for this node's spec is recorded and not yet in effect.

        Returns the fingerprint of the node's own running command. The window ends, and
        this raises, once the later command is applied, once a still later applied
        generation exists, or when the later command names another spec. Every other
        inconsistency raises as well: nothing here is a reason to keep a node trading.
        """
        instance = str(original.deployment_instance_id)
        desired_row = connection.execute(
            "SELECT * FROM desired_deployments WHERE deployment_instance_id = ?", (instance,)
        ).fetchone()
        gate = connection.execute(
            "SELECT * FROM runner_opening_gate WHERE deployment_instance_id = ?", (instance,)
        ).fetchone()
        if desired_row is None or gate is None:
            raise RunnerStateDurabilityError("opening gate or signed desired command is missing")
        desired = self._platform_verified_desired(connection, original.deployment_instance_id)
        command = desired.command
        if not _is_same_spec_successor(
            command, original, tenant_id=self._tenant_id, runner_id=self._runner_id
        ):
            raise OpeningGateGenerationDiffers("opening gate differs from current signed authority")
        expected = {
            "tenant_id": command.tenant_id,
            "trading_mode": command.trading_mode,
            "runner_id": str(command.runner_id),
            "deployment_spec_id": str(command.deployment_spec_id),
            "deployment_spec_digest": command.deployment_spec_digest,
            "generation": command.generation,
        }
        if (
            any(desired_row[key] != value or gate[key] != value for key, value in expected.items())
            or gate["command_fingerprint"] != desired.command_fingerprint
            or desired_row["command_fingerprint"] != desired.command_fingerprint
            or gate["state"]
            != ("awaiting_release" if command.lifecycle_state == "running" else "revoked")
        ):
            raise RunnerStateAuthorityError("opening gate differs from its later signed command")
        status = desired_row["desired_status"]
        if status == "applied":
            raise OpeningGateGenerationDiffers("the later signed command has taken effect")
        if status not in {"recorded", "quarantined"}:
            raise RunnerStateDurabilityError("the later signed command has an invalid status")
        lifecycle = connection.execute(
            "SELECT lifecycle_state, command_fingerprint FROM runner_opening_lifecycle "
            "WHERE instance_id = ? AND generation = ?",
            (instance, original.generation),
        ).fetchone()
        if lifecycle is None or lifecycle["lifecycle_state"] != "running":
            raise RunnerStateAuthorityError("a retiring node has no running command history")
        fingerprint = str(lifecycle["command_fingerprint"])
        applied = connection.execute(
            "SELECT generation, command_fingerprint, deployment_spec_id, deployment_spec_digest "
            "FROM applied_deployments WHERE deployment_instance_id = ?",
            (instance,),
        ).fetchone()
        if applied is not None:
            # Applied generations only move forward, and only an applied outcome moves
            # them. A node may have been released before its own row was written.
            if applied["generation"] > original.generation:
                raise OpeningGateGenerationDiffers("a later applied command replaced this node")
            if applied["generation"] == original.generation and (
                applied["command_fingerprint"] != fingerprint
                or applied["deployment_spec_id"] != str(original.deployment_spec_id)
                or applied["deployment_spec_digest"] != original.deployment_spec_digest
            ):
                raise RunnerStateAuthorityError(
                    "the applied command at this generation is not the node's own"
                )
        return fingerprint

    def retiring_snapshot_on_control(
        self, connection: sqlite3.Connection, context: PlatformProcessContext
    ) -> PlatformProcessSnapshot:
        """The process snapshot of a retiring node, under the context it was claimed with.

        The current desired command belongs to the later generation, so the ordinary
        snapshot cannot be built for this node. This keeps the original context and
        proves instead that the later command keeps its spec and has not taken effect."""
        if connection is None or connection is not self._outbox._opening_control.connection:
            raise PlatformFenceError("platform_storage_identity_invalid")
        try:
            storage = self._outbox._platform_storage_snapshot_on(
                connection, self._outbox.path.lstat()
            )
        except (OSError, sqlite3.Error, ValueError, TypeError) as error:
            raise PlatformFenceError("platform_storage_unavailable") from error
        try:
            self._require_retiring_successor(connection, context.authority)
        except (
            RunnerStateAuthorityError,
            RunnerStateDurabilityError,
            sqlite3.Error,
            KeyError,
            ValueError,
            TypeError,
        ) as error:
            raise PlatformFenceError("platform_desired_stale") from error
        return self._platform_snapshot_for_context(connection, storage, context)

    async def commit_untrusted_command_rejection(
        self,
        *,
        delivery_id: str,
        exact_subject: str,
        raw_envelope_digest: str,
        reason_code: Literal["invalid_signature", "invalid_schema", "unsupported_version"],
    ) -> DurableCommandOutcome:
        return await asyncio.to_thread(
            self._commit_untrusted_command_rejection,
            delivery_id,
            exact_subject,
            raw_envelope_digest,
            reason_code,
        )

    def _commit_untrusted_command_rejection(
        self,
        delivery_id: str,
        exact_subject: str,
        raw_envelope_digest: str,
        reason_code: str,
    ) -> DurableCommandOutcome:
        delivery = _non_empty(delivery_id, "delivery_id")
        subject = _non_empty(exact_subject, "exact_subject")
        _state_digest(raw_envelope_digest, "raw_envelope_digest")
        if reason_code not in {
            "invalid_signature",
            "invalid_schema",
            "unsupported_version",
        }:
            raise RunnerStateDurabilityError("untrusted rejection reason code is invalid")
        outcome_id = str(
            runner_fact_event_id(
                "untrusted_command_rejection",
                self._tenant_id,
                self._runner_id,
                subject,
                raw_envelope_digest,
                reason_code,
            )
        )
        with self._outbox._connect() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO command_outcomes (
                    outcome_id, delivery_id, tenant_id, runner_id, exact_subject,
                    raw_envelope_digest, outcome, reason_code,
                    durable_disposition, recorded_at_ns
                ) VALUES (?, ?, ?, ?, ?, ?, 'untrusted_rejection', ?, 'term', ?)
                """,
                (
                    outcome_id,
                    delivery,
                    self._tenant_id,
                    str(self._runner_id),
                    subject,
                    raw_envelope_digest,
                    reason_code,
                    time.time_ns(),
                ),
            )
        return DurableCommandOutcome(
            outcome_id=outcome_id,
            outcome=CommandTerminalOutcome.UNTRUSTED_REJECTION,
            durable_disposition=InboundCommandDisposition.TERM,
            # Also where the row was there already: the same bytes may come again.
            committed=True,
        )

    async def commit_verified_terminal_outcome(
        self,
        *,
        delivery_id: str,
        verified: VerifiedRunnerCommand,
        outcome: Literal["conflict", "stale", "retry_exhausted"],
        reason_code: str,
    ) -> DurableCommandOutcome:
        """Commit and sign a command that will not be applied.

        The fact says the instance is stopped; a conflict or an exhausted command
        also quarantines the desired and applied rows. The command runtime commits
        those two only once the engine reports no node of the instance. A stale
        command is older than the desired one and concerns a generation already
        replaced; intake commits it without touching the engine.
        """
        result = await self.commit_verified_command_outcome_and_enqueue_fact(
            delivery_id=delivery_id,
            verified=verified,
            outcome=outcome,
            reason_code=reason_code,
            engine_handle=None,
            observed_status="quarantined" if outcome != "stale" else "stale_rejected",
            lifecycle_state="stopped",
            reject_if_applied=True,
        )
        return DurableCommandOutcome(
            outcome_id=result.outcome_id,
            outcome=CommandTerminalOutcome(outcome),
            durable_disposition=result.durable_disposition,
            committed=result.committed,
        )

    async def commit_applied_and_enqueue_lifecycle(
        self,
        *,
        delivery_id: str,
        verified: VerifiedRunnerCommand,
        engine_handle: str | None,
        observed_status: str,
        artifact_activation_id: str | None = None,
        artifact_policy_id: str | None = None,
        start_equity: StartEquity | None = None,
    ) -> CommandOutcomeCommitResult:
        return await self._commit_outcome(
            delivery_id=delivery_id,
            verified=verified,
            outcome="applied",
            reason_code="applied",
            engine_handle=engine_handle,
            observed_status=observed_status,
            lifecycle_state=verified.command.lifecycle_state,
            artifact_activation_id=artifact_activation_id,
            artifact_policy_id=artifact_policy_id,
            reject_if_applied=False,
            stop_terminal=None,
            start_equity=start_equity,
        )

    def hold_start_facts(self, verified: VerifiedRunnerCommand) -> None:
        """Keep back this instance's facts until its start, or its refusal, is recorded."""

        self._outbox.hold_start_facts(self._authority_for_verified(verified))

    async def commit_recovered_engine_ready(
        self,
        *,
        verified: VerifiedRunnerCommand,
        engine_handle: str,
        observed_status: str,
        artifact_activation_id: str | None = None,
        artifact_policy_id: str | None = None,
    ) -> None:
        """Persist a rebuilt process-local engine without duplicating applied facts."""

        await asyncio.to_thread(
            self._commit_recovered_engine_ready,
            verified,
            engine_handle,
            observed_status,
            artifact_activation_id,
            artifact_policy_id,
        )

    def _commit_recovered_engine_ready(
        self,
        verified: VerifiedRunnerCommand,
        engine_handle: str,
        observed_status: str,
        artifact_activation_id: str | None,
        artifact_policy_id: str | None,
    ) -> None:
        handle = _non_empty(engine_handle, "engine_handle")
        observed = _non_empty(observed_status, "observed_status")
        command = verified.command
        self._validated_command_material(
            command,
            verified.command_fingerprint,
            verified.verification_receipt,
        )
        connection = self._outbox._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            desired = connection.execute(
                "SELECT * FROM desired_deployments WHERE deployment_instance_id = ?",
                (str(command.deployment_instance_id),),
            ).fetchone()
            applied = connection.execute(
                "SELECT * FROM applied_deployments WHERE deployment_instance_id = ?",
                (str(command.deployment_instance_id),),
            ).fetchone()
            if desired is None or applied is None:
                raise RunnerStateDurabilityError(
                    "engine recovery requires durable desired and applied state"
                )
            self._require_desired_authority(desired, command)
            _require_not_superseded(
                desired, verified, "engine recovery belongs to a superseded command"
            )
            if (
                desired["desired_status"] != "applied"
                or int(applied["generation"]) != command.generation
                or applied["command_fingerprint"] != verified.command_fingerprint
            ):
                raise RunnerStateDurabilityError(
                    "engine recovery differs from current applied authority"
                )
            if artifact_activation_id is not None:
                activation = connection.execute(
                    """
                    SELECT 1 FROM artifact_activation
                    WHERE activation_id = ? AND deployment_instance_id = ?
                      AND generation = ? AND state = 'active'
                    """,
                    (
                        artifact_activation_id,
                        str(command.deployment_instance_id),
                        command.generation,
                    ),
                ).fetchone()
                if activation is None:
                    raise RunnerStateDurabilityError(
                        "recovered engine artifact activation is absent or quarantined"
                    )
            lease = connection.execute(
                """
                SELECT restart_count FROM command_in_progress_lease
                WHERE deployment_instance_id = ? AND generation = ?
                  AND command_fingerprint = ?
                """,
                (
                    str(command.deployment_instance_id),
                    command.generation,
                    verified.command_fingerprint,
                ),
            ).fetchone()
            restart_count = max(
                int(applied["restart_count"]),
                int(lease["restart_count"]) if lease is not None else 0,
            )
            connection.execute(
                """
                UPDATE applied_deployments
                SET engine_handle = ?, observed_status = ?, restart_count = ?,
                    quarantine_reason = NULL, artifact_activation_id = ?,
                    artifact_policy_id = ?, updated_at_ns = ?
                WHERE deployment_instance_id = ?
                """,
                (
                    handle,
                    observed,
                    restart_count,
                    artifact_activation_id,
                    artifact_policy_id,
                    time.time_ns(),
                    str(command.deployment_instance_id),
                ),
            )
            connection.execute(
                "DELETE FROM command_in_progress_lease WHERE deployment_instance_id = ?",
                (str(command.deployment_instance_id),),
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    async def commit_verified_command_outcome_and_enqueue_fact(
        self,
        *,
        delivery_id: str,
        verified: VerifiedRunnerCommand,
        outcome: Literal["applied", "conflict", "stale", "retry_exhausted"],
        reason_code: str,
        engine_handle: str | None,
        observed_status: str,
        lifecycle_state: str,
        artifact_activation_id: str | None = None,
        artifact_policy_id: str | None = None,
        reject_if_applied: bool = False,
    ) -> CommandOutcomeCommitResult:
        return await self._commit_outcome(
            delivery_id=delivery_id,
            verified=verified,
            outcome=outcome,
            reason_code=reason_code,
            engine_handle=engine_handle,
            observed_status=observed_status,
            lifecycle_state=lifecycle_state,
            artifact_activation_id=artifact_activation_id,
            artifact_policy_id=artifact_policy_id,
            reject_if_applied=reject_if_applied,
            stop_terminal=None,
        )

    async def commit_stop_applied_and_enqueue_terminal(
        self,
        *,
        delivery_id: str,
        verified: VerifiedRunnerCommand,
        boundary: EngineStopBoundary,
        causes: frozenset[str],
    ) -> CommandOutcomeCommitResult:
        """Commit a signed stop once its node is known not to be running.

        One transaction holds the owed month close, the applied lifecycle fact,
        the terminal valuation (when the runner declared it), the stream seal and
        the unique stop outcome. An already committed stop returns what it stored;
        nothing is rebuilt or signed again.
        """
        if str(verified.command.lifecycle_state) != "stopped":
            raise RunnerStateDurabilityError("a terminal valuation commit requires a stop command")
        if not boundary.reaped:
            raise RunnerStateDurabilityError("a stop is applied only once its node is reaped")
        return await self._commit_outcome(
            delivery_id=delivery_id,
            verified=verified,
            outcome="applied",
            reason_code="applied",
            engine_handle=None,
            observed_status="stopped",
            lifecycle_state="stopped",
            artifact_activation_id=None,
            artifact_policy_id=None,
            reject_if_applied=False,
            stop_terminal=_StopTerminalRequest(boundary=boundary, causes=frozenset(causes)),
        )

    async def _commit_outcome(
        self,
        *,
        delivery_id: str,
        verified: VerifiedRunnerCommand,
        outcome: Literal["applied", "conflict", "stale", "retry_exhausted"],
        reason_code: str,
        engine_handle: str | None,
        observed_status: str,
        lifecycle_state: str,
        artifact_activation_id: str | None,
        artifact_policy_id: str | None,
        reject_if_applied: bool,
        stop_terminal: _StopTerminalRequest | None,
        start_equity: StartEquity | None = None,
    ) -> CommandOutcomeCommitResult:
        authority = self._authority_for_verified(verified)
        lifecycle_fact = _command_lifecycle_fact(
            authority=authority,
            command_fingerprint=verified.command_fingerprint,
            outcome=outcome,
            lifecycle_state=lifecycle_state,
        )
        return await asyncio.to_thread(
            self._commit_verified_command_outcome_and_enqueue_fact,
            delivery_id,
            verified,
            authority,
            outcome,
            reason_code,
            engine_handle,
            observed_status,
            lifecycle_fact,
            artifact_activation_id,
            artifact_policy_id,
            reject_if_applied,
            stop_terminal,
            start_equity,
        )

    def _commit_verified_command_outcome_and_enqueue_fact(
        self,
        delivery_id: str,
        verified: VerifiedRunnerCommand,
        authority: RunnerFactAuthority,
        outcome: str,
        reason_code: str,
        engine_handle: str | None,
        observed_status: str,
        lifecycle_fact: Mapping[str, Any],
        artifact_activation_id: str | None,
        artifact_policy_id: str | None,
        reject_if_applied: bool,
        stop_terminal: _StopTerminalRequest | None = None,
        start_equity: StartEquity | None = None,
    ) -> CommandOutcomeCommitResult:
        if outcome not in {"applied", "conflict", "stale", "retry_exhausted"}:
            raise RunnerStateDurabilityError("verified command outcome is invalid")
        delivery = _non_empty(delivery_id, "delivery_id")
        reason = _non_empty(reason_code, "reason_code")
        observed = _non_empty(observed_status, "observed_status")
        command = verified.command
        self._validated_command_material(
            command,
            verified.command_fingerprint,
            verified.verification_receipt,
        )
        expected_event_id = str(
            command_lifecycle_event_id(
                tenant_id=command.tenant_id,
                trading_mode=command.trading_mode,
                runner_id=command.runner_id,
                deployment_instance_id=command.deployment_instance_id,
                deployment_spec_id=command.deployment_spec_id,
                deployment_spec_digest=command.deployment_spec_digest,
                generation=command.generation,
                lifecycle_state=str(lifecycle_fact.get("lifecycle_state") or ""),
                command_fingerprint=verified.command_fingerprint,
                outcome=outcome,
            )
        )
        if lifecycle_fact.get("event_id") != expected_event_id:
            raise RunnerStateDurabilityError("lifecycle event id is not deterministic")
        disposition = (
            InboundCommandDisposition.ACK
            if outcome == "applied"
            else InboundCommandDisposition.TERM
        )
        outcome_id = str(
            runner_fact_event_id(
                "command_outcome",
                command.deployment_instance_id,
                command.deployment_spec_id,
                command.generation,
                verified.command_fingerprint,
                outcome,
                reason,
            )
        )
        connection = self._outbox._connect()
        held: list[_HeldStartFacts] | None = None
        try:
            connection.execute("BEGIN IMMEDIATE")
            if reject_if_applied and outcome == "retry_exhausted":
                applied = connection.execute(
                    """
                    SELECT 1 FROM command_outcomes
                    WHERE tenant_id = ? AND trading_mode = ? AND runner_id = ?
                      AND deployment_instance_id = ? AND generation = ?
                      AND command_fingerprint = ? AND outcome = 'applied'
                    LIMIT 1
                    """,
                    (
                        command.tenant_id,
                        command.trading_mode,
                        str(command.runner_id),
                        str(command.deployment_instance_id),
                        command.generation,
                        verified.command_fingerprint,
                    ),
                ).fetchone()
                if applied is not None:
                    raise RunnerStateDurabilityError(
                        "retry-exhausted outcome cannot overwrite an already applied command"
                    )
            existing = connection.execute(
                "SELECT * FROM command_outcomes WHERE outcome_id = ?",
                (outcome_id,),
            ).fetchone()
            if existing is not None:
                connection.commit()
                return CommandOutcomeCommitResult(
                    outcome_id=outcome_id,
                    outcome=outcome,
                    durable_disposition=InboundCommandDisposition(existing["durable_disposition"]),
                    lifecycle_batch_id=(
                        UUID(existing["lifecycle_batch_id"])
                        if existing["lifecycle_batch_id"]
                        else None
                    ),
                    committed=False,
                )
            stop_command = str(command.lifecycle_state) == "stopped"
            if stop_command and outcome in {"applied", "retry_exhausted"}:
                self._claim_stop_outcome(connection, verified, outcome)
            if outcome == "applied" and not stop_command and stop_terminal is not None:
                raise RunnerStateDurabilityError("a terminal valuation belongs to a stop command")
            if stop_command and outcome == "applied" and stop_terminal is None:
                # Every applied stop goes through the boundary-aware commit, so that
                # its seal and terminal fact can never be skipped by another path.
                raise RunnerStateDurabilityError(
                    "a stop command is applied only with its stop boundary"
                )
            desired = connection.execute(
                "SELECT * FROM desired_deployments WHERE deployment_instance_id = ?",
                (str(command.deployment_instance_id),),
            ).fetchone()
            if desired is None:
                raise RunnerStateDurabilityError(
                    "verified outcome requires a durable desired command"
                )
            self._require_desired_authority(desired, command)
            if outcome in {"applied", "retry_exhausted"}:
                _require_not_superseded(
                    desired, verified, "verified outcome belongs to a superseded command"
                )
            if outcome in {"applied", "retry_exhausted"} and (
                int(desired["generation"]) != command.generation
                or desired["command_fingerprint"] != verified.command_fingerprint
            ):
                raise RunnerStateDurabilityError(
                    "verified outcome differs from the current desired command"
                )
            if outcome == "conflict" and (
                int(desired["generation"]) != command.generation
                or desired["command_fingerprint"] == verified.command_fingerprint
            ):
                raise RunnerStateDurabilityError("conflict outcome lacks a durable conflict")
            if outcome == "stale" and int(desired["generation"]) <= command.generation:
                raise RunnerStateDurabilityError("stale outcome is not older than desired state")
            lease = connection.execute(
                """
                SELECT restart_count FROM command_in_progress_lease
                WHERE deployment_instance_id = ? AND generation = ?
                  AND command_fingerprint = ?
                """,
                (
                    str(command.deployment_instance_id),
                    command.generation,
                    verified.command_fingerprint,
                ),
            ).fetchone()
            restart_count = int(lease["restart_count"]) if lease is not None else 0
            if artifact_activation_id is not None:
                activation = connection.execute(
                    """
                    SELECT * FROM artifact_activation
                    WHERE activation_id = ? AND deployment_instance_id = ?
                      AND generation = ? AND state = 'active'
                    """,
                    (
                        artifact_activation_id,
                        str(command.deployment_instance_id),
                        command.generation,
                    ),
                ).fetchone()
                if activation is None:
                    raise RunnerStateDurabilityError(
                        "applied command artifact activation is absent or quarantined"
                    )
            if outcome == "applied":
                connection.execute(
                    """
                    INSERT INTO applied_deployments (
                        deployment_instance_id, deployment_spec_id,
                        deployment_spec_digest, generation, command_fingerprint,
                        engine_handle, observed_status, restart_count,
                        quarantine_reason, artifact_activation_id, artifact_policy_id,
                        updated_at_ns
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)
                    ON CONFLICT(deployment_instance_id) DO UPDATE SET
                        deployment_spec_id = excluded.deployment_spec_id,
                        deployment_spec_digest = excluded.deployment_spec_digest,
                        generation = excluded.generation,
                        command_fingerprint = excluded.command_fingerprint,
                        engine_handle = excluded.engine_handle,
                        observed_status = excluded.observed_status,
                        restart_count = excluded.restart_count,
                        quarantine_reason = NULL,
                        artifact_activation_id = COALESCE(
                            excluded.artifact_activation_id,
                            applied_deployments.artifact_activation_id
                        ),
                        artifact_policy_id = COALESCE(
                            excluded.artifact_policy_id,
                            applied_deployments.artifact_policy_id
                        ),
                        updated_at_ns = excluded.updated_at_ns
                    """,
                    (
                        str(command.deployment_instance_id),
                        str(command.deployment_spec_id),
                        command.deployment_spec_digest,
                        command.generation,
                        verified.command_fingerprint,
                        engine_handle,
                        observed,
                        restart_count,
                        artifact_activation_id,
                        artifact_policy_id,
                        time.time_ns(),
                    ),
                )
            elif outcome in {"conflict", "retry_exhausted"}:
                connection.execute(
                    """
                    UPDATE desired_deployments
                    SET desired_status = 'quarantined', quarantine_reason = ?,
                        updated_at_ns = ?
                    WHERE deployment_instance_id = ?
                    """,
                    (reason, time.time_ns(), str(command.deployment_instance_id)),
                )
                connection.execute(
                    """
                    UPDATE applied_deployments
                    SET observed_status = 'quarantined', quarantine_reason = ?,
                        updated_at_ns = ?
                    WHERE deployment_instance_id = ?
                    """,
                    (reason, time.time_ns(), str(command.deployment_instance_id)),
                )
            batch_facts: tuple[Mapping[str, Any], ...] = (lifecycle_fact,)
            # The outcome a pending refusal waited for is the outcome committed here.
            connection.execute(
                f"""
                DELETE FROM {REFUSAL_PENDING_STOP_TABLE}
                WHERE deployment_instance_id = ? AND generation = ?
                  AND command_fingerprint = ?
                """,
                (
                    str(command.deployment_instance_id),
                    command.generation,
                    verified.command_fingerprint,
                ),
            )
            if stop_terminal is not None:
                self._enqueue_owed_month_close(connection, authority)
                terminal = self._stop_terminal_fact(connection, verified, authority, stop_terminal)
                if terminal is not None:
                    batch_facts = (lifecycle_fact, terminal)
                    connection.execute(
                        """
                        UPDATE runner_stop_terminal SET terminal_event_id = ?
                        WHERE deployment_instance_id = ? AND generation = ?
                          AND command_fingerprint = ?
                        """,
                        (
                            terminal["event_id"],
                            str(command.deployment_instance_id),
                            command.generation,
                            verified.command_fingerprint,
                        ),
                    )
                connection.execute(
                    "DELETE FROM runner_stop_pending_reap WHERE deployment_instance_id = ?",
                    (str(command.deployment_instance_id),),
                )
            if outcome == "applied" and str(command.lifecycle_state) == "running":
                connection.execute(
                    """
                    INSERT INTO runner_last_running_generation (
                        deployment_instance_id, generation, command_fingerprint, recorded_at_ns
                    ) VALUES (?, ?, ?, ?)
                    ON CONFLICT(deployment_instance_id) DO UPDATE SET
                        generation = excluded.generation,
                        command_fingerprint = excluded.command_fingerprint,
                        recorded_at_ns = excluded.recorded_at_ns
                    """,
                    (
                        str(command.deployment_instance_id),
                        command.generation,
                        verified.command_fingerprint,
                        time.time_ns(),
                    ),
                )
            # An outcome of an older command says nothing about the start still running.
            if outcome != "stale":
                held = self._outbox._start_held.pop(authority.stream_key, None)
            if held is not None:
                if outcome == "applied" and str(command.lifecycle_state) == "running":
                    self._enqueue_start_equity(connection, authority, start_equity)
                elif stop_terminal is not None:
                    # A stop seals the stream behind its own fact.
                    self._outbox._release_start_facts(connection, held)
            lifecycle_batch_id = self._outbox._enqueue_in_transaction(
                connection,
                authority,
                self._identity,
                batch_facts,
            )
            if held is not None and stop_terminal is None:
                self._outbox._release_start_facts(connection, held)
            connection.execute(
                """
                INSERT INTO command_outcomes (
                    outcome_id, delivery_id, tenant_id, trading_mode, runner_id,
                    deployment_instance_id, generation, command_fingerprint,
                    exact_subject, outcome, reason_code, durable_disposition,
                    lifecycle_batch_id, recorded_at_ns
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    outcome_id,
                    delivery,
                    command.tenant_id,
                    command.trading_mode,
                    str(command.runner_id),
                    str(command.deployment_instance_id),
                    command.generation,
                    verified.command_fingerprint,
                    command.verified_subject,
                    outcome,
                    reason,
                    disposition.value,
                    str(lifecycle_batch_id) if lifecycle_batch_id else None,
                    time.time_ns(),
                ),
            )
            if outcome == "applied":
                connection.execute(
                    """
                    UPDATE desired_deployments
                    SET desired_status = 'applied', updated_at_ns = ?
                    WHERE deployment_instance_id = ?
                    """,
                    (time.time_ns(), str(command.deployment_instance_id)),
                )
            connection.execute(
                "DELETE FROM command_in_progress_lease WHERE deployment_instance_id = ?",
                (str(command.deployment_instance_id),),
            )
            connection.commit()
            return CommandOutcomeCommitResult(
                outcome_id=outcome_id,
                outcome=outcome,
                durable_disposition=disposition,
                lifecycle_batch_id=lifecycle_batch_id,
                committed=True,
            )
        except Exception:
            if held is not None:
                # Still inside the write transaction: nobody else can have changed it.
                self._outbox._start_held[authority.stream_key] = held
            connection.rollback()
            raise
        finally:
            connection.close()

    def _enqueue_start_equity(
        self,
        connection: sqlite3.Connection,
        authority: RunnerFactAuthority,
        start_equity: StartEquity | None,
    ) -> None:
        """The instance's first equity, ahead of the outcome that says it started."""

        if start_equity is None or start_equity.authority != authority:
            raise RunnerStateDurabilityError("this start requires its own first equity")
        for alternative in (start_equity.plan.primary, start_equity.plan.fallback or ()):
            equities = [fact for fact in alternative if fact.get("kind") == "equity_snapshot"]
            if alternative and (
                len(equities) != 1 or equities[0].get("trading_gate") != "awaiting_release"
            ):
                raise RunnerStateDurabilityError(
                    "a first equity is one amount observed before any release"
                )
        if (
            self._outbox._enqueue_plan_in_transaction(
                connection, authority, self._identity, start_equity.plan, start=True
            )
            is None
        ):
            raise RunnerStateDurabilityError("a first equity must be newly observed")

    @staticmethod
    def _claim_stop_outcome(
        connection: sqlite3.Connection,
        verified: VerifiedRunnerCommand,
        outcome: str,
    ) -> None:
        """One stop command ends once: applied and retry-exhausted exclude each other."""
        command = verified.command
        key = (
            str(command.deployment_instance_id),
            command.generation,
            verified.command_fingerprint,
        )
        existing = connection.execute(
            """
            SELECT outcome FROM runner_stop_terminal
            WHERE deployment_instance_id = ? AND generation = ? AND command_fingerprint = ?
            """,
            key,
        ).fetchone()
        if existing is not None and existing[0] != outcome:
            if existing[0] == "applied":
                raise RunnerStateDurabilityError(
                    "stop command is already applied; it cannot also end retry-exhausted"
                )
            raise RunnerStateDurabilityError(
                "stop command already ended retry-exhausted; it cannot also be applied"
            )
        if existing is None:
            connection.execute(
                """
                INSERT INTO runner_stop_terminal (
                    deployment_instance_id, generation, command_fingerprint, outcome,
                    terminal_event_id, recorded_at_ns
                ) VALUES (?, ?, ?, ?, NULL, ?)
                """,
                (*key, outcome, time.time_ns()),
            )

    def _enqueue_owed_month_close(
        self, connection: sqlite3.Connection, authority: RunnerFactAuthority
    ) -> None:
        """A month the stream crossed out of is closed before the stream is sealed."""
        owed = connection.execute(
            """
            SELECT period, closed_at, authority_json FROM runner_fact_owed_month_close
            WHERE stream_key = ?
            """,
            (authority.stream_key,),
        ).fetchone()
        if owed is None:
            return
        # The close belongs to the generation whose settlement scope it closes,
        # which is the one that crossed the month, not the stop's.
        month_authority = _authority_from_document(json.loads(owed["authority_json"]))
        if month_authority.stream_key != authority.stream_key:
            raise RunnerStateDurabilityError("owed month close belongs to another stream")
        self._outbox._enqueue_in_transaction(
            connection,
            month_authority,
            self._identity,
            (
                settlement_period_closed(
                    event_id=runner_fact_event_id(
                        authority.stream_key, "settlement_period", owed["period"]
                    ),
                    period=owed["period"],
                    closed_at=owed["closed_at"],
                ),
            ),
        )

    def _stop_terminal_fact(
        self,
        connection: sqlite3.Connection,
        verified: VerifiedRunnerCommand,
        authority: RunnerFactAuthority,
        request: _StopTerminalRequest,
    ) -> dict[str, Any] | None:
        """Build the terminal valuation from durable inputs alone.

        The stopped node's runtime context is gone by now, and after a restart it
        never existed in this process; the account scope comes from the signed
        command, the closed generation and the prior equity from this database.
        """
        settings = self._terminal_valuation
        if settings is None:
            return None
        command = verified.command
        spec = command.to_runtime_spec()
        running = connection.execute(
            "SELECT generation FROM runner_last_running_generation WHERE deployment_instance_id = ?",
            (str(command.deployment_instance_id),),
        ).fetchone()
        closes_generation = int(running[0]) if running is not None else None
        if closes_generation is not None and closes_generation >= command.generation:
            raise RunnerStateDurabilityError(
                "the last running generation is not older than the stop command"
            )
        equity = connection.execute(
            """
            SELECT event_id, seq, amount, currency, observed_at FROM runner_fact_last_equity
            WHERE stream_key = ?
            """,
            (authority.stream_key,),
        ).fetchone()
        prior_equity = (
            None
            if equity is None
            else {
                "event_id": equity["event_id"],
                "seq": int(equity["seq"]),
                "amount": equity["amount"],
                "currency": equity["currency"],
                "observed_at": equity["observed_at"],
            }
        )
        policy = spec.shutdown_policy
        position_policy = (
            "preserve"
            if policy is None
            else str(getattr(policy.position_policy, "value", policy.position_policy))
        )
        return stop_boundary_terminal_valuation(
            authority=authority,
            issuer_key_id=self._identity.key_id,
            command_fingerprint=verified.command_fingerprint,
            closes_generation=closes_generation,
            account_scope={
                "venue": settings.venue_for_connector(spec.connector),
                "credential_scope_id": str(spec.credential_scope.scope_id),
                "credential_scope_digest": spec.credential_scope.scope_digest,
                # Not declared: no sub-account or wallet is bound to a deployment.
                "sub_account": None,
                "wallet_type": None,
            },
            valuation_source=(
                "simulated_account" if authority.trading_mode == "sandbox" else "venue_account"
            ),
            position_policy=position_policy,  # type: ignore[arg-type]
            boundary=request.boundary,
            causes=request.causes,
            prior_equity=prior_equity,
        )

    async def record_stop_pending_reap(
        self,
        *,
        delivery_id: str,
        verified: VerifiedRunnerCommand,
        stop_requested_at: datetime,
    ) -> None:
        await asyncio.to_thread(
            self._record_stop_pending_reap, delivery_id, verified, stop_requested_at
        )

    def _record_stop_pending_reap(
        self,
        delivery_id: str,
        verified: VerifiedRunnerCommand,
        stop_requested_at: datetime,
    ) -> None:
        command = verified.command
        if str(command.lifecycle_state) != "stopped":
            raise RunnerStateDurabilityError("only a stop command waits for its node's reap")
        with self._outbox._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            desired = connection.execute(
                "SELECT * FROM desired_deployments WHERE deployment_instance_id = ?",
                (str(command.deployment_instance_id),),
            ).fetchone()
            if desired is None or (
                int(desired["generation"]) != command.generation
                or desired["command_fingerprint"] != verified.command_fingerprint
            ):
                raise RunnerStateDurabilityError(
                    "a pending reap requires the current durable stop command"
                )
            connection.execute(
                """
                INSERT INTO runner_stop_pending_reap (
                    deployment_instance_id, generation, command_fingerprint, delivery_id,
                    stop_requested_at, recorded_at_ns
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(deployment_instance_id) DO UPDATE SET
                    generation = excluded.generation,
                    command_fingerprint = excluded.command_fingerprint,
                    delivery_id = excluded.delivery_id,
                    stop_requested_at = excluded.stop_requested_at,
                    recorded_at_ns = excluded.recorded_at_ns
                """,
                (
                    str(command.deployment_instance_id),
                    command.generation,
                    verified.command_fingerprint,
                    _non_empty(delivery_id, "delivery_id"),
                    _timestamp(stop_requested_at, "stop_requested_at"),
                    time.time_ns(),
                ),
            )

    async def list_pending_stop_reaps(self) -> tuple[PendingStopReap, ...]:
        return await asyncio.to_thread(self._list_pending_stop_reaps)

    def _list_pending_stop_reaps(self) -> tuple[PendingStopReap, ...]:
        with self._outbox._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM runner_stop_pending_reap ORDER BY recorded_at_ns"
            ).fetchall()
        pending: list[PendingStopReap] = []
        for row in rows:
            durable = self._load_durable_desired_command(UUID(row["deployment_instance_id"]))
            if (
                durable.command.generation != int(row["generation"])
                or durable.command_fingerprint != row["command_fingerprint"]
            ):
                # A newer signed command replaced this stop while its node was
                # being reaped; the stop cannot be applied, and its absence keeps
                # settlement fail closed.
                _log.error(
                    "runner_pending_stop_superseded",
                    deployment_instance_id=row["deployment_instance_id"],
                    generation=int(row["generation"]),
                )
                continue
            pending.append(
                PendingStopReap(
                    delivery_id=row["delivery_id"],
                    verified=VerifiedRunnerCommand(
                        command=durable.command,
                        command_fingerprint=durable.command_fingerprint,
                        verification_receipt=durable.verification_receipt,
                    ),
                    stop_requested_at=datetime.fromisoformat(
                        row["stop_requested_at"].replace("Z", "+00:00")
                    ),
                )
            )
        return tuple(pending)

    async def record_in_progress_lease(
        self,
        *,
        delivery_id: str,
        verified: VerifiedRunnerCommand,
        lease_until_ns: int,
    ) -> None:
        await asyncio.to_thread(
            self._record_in_progress_lease,
            delivery_id,
            verified,
            lease_until_ns,
        )

    def _record_in_progress_lease(
        self,
        delivery_id: str,
        verified: VerifiedRunnerCommand,
        lease_until_ns: int,
    ) -> None:
        if type(lease_until_ns) is not int or lease_until_ns <= time.time_ns():
            raise RunnerStateDurabilityError("in-progress lease must expire in the future")
        with self._outbox._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            desired = connection.execute(
                "SELECT * FROM desired_deployments WHERE deployment_instance_id = ?",
                (str(verified.command.deployment_instance_id),),
            ).fetchone()
            if desired is None:
                raise RunnerStateDurabilityError(
                    "in-progress lease requires the current durable desired command"
                )
            if (
                int(desired["generation"]) != verified.command.generation
                or desired["command_fingerprint"] != verified.command_fingerprint
            ):
                raise RunnerStateSupersededError(
                    "in-progress lease requires the current durable desired command"
                )
            applied = connection.execute(
                """SELECT restart_count FROM applied_deployments
                   WHERE deployment_instance_id = ? AND generation = ?
                     AND command_fingerprint = ?""",
                (
                    str(verified.command.deployment_instance_id),
                    verified.command.generation,
                    verified.command_fingerprint,
                ),
            ).fetchone()
            restart_count = int(applied["restart_count"]) if applied is not None else 0
            connection.execute(
                """
                INSERT INTO command_in_progress_lease (
                    deployment_instance_id, delivery_id, generation,
                    command_fingerprint, lease_until_ns, restart_count,
                    last_reason_code, updated_at_ns
                ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?)
                ON CONFLICT(deployment_instance_id) DO UPDATE SET
                    delivery_id = excluded.delivery_id,
                    restart_count = CASE
                        WHEN command_in_progress_lease.generation != excluded.generation
                          OR command_in_progress_lease.command_fingerprint
                             != excluded.command_fingerprint
                        THEN excluded.restart_count
                        ELSE MAX(command_in_progress_lease.restart_count, excluded.restart_count) END,
                    last_reason_code = CASE
                        WHEN command_in_progress_lease.generation != excluded.generation
                          OR command_in_progress_lease.command_fingerprint
                             != excluded.command_fingerprint
                        THEN NULL ELSE command_in_progress_lease.last_reason_code END,
                    generation = excluded.generation,
                    command_fingerprint = excluded.command_fingerprint,
                    lease_until_ns = excluded.lease_until_ns,
                    updated_at_ns = excluded.updated_at_ns
                """,
                (
                    str(verified.command.deployment_instance_id),
                    _non_empty(delivery_id, "delivery_id"),
                    verified.command.generation,
                    verified.command_fingerprint,
                    lease_until_ns,
                    restart_count,
                    time.time_ns(),
                ),
            )

    async def load_engine_lifecycle_state(
        self, verified: VerifiedRunnerCommand
    ) -> EngineLifecycleDurableState:
        return await asyncio.to_thread(self._load_engine_lifecycle_state, verified)

    def _load_engine_lifecycle_state(
        self, verified: VerifiedRunnerCommand
    ) -> EngineLifecycleDurableState:
        self._validated_command_material(
            verified.command,
            verified.command_fingerprint,
            verified.verification_receipt,
        )
        command = verified.command
        with self._outbox._connect() as connection:
            desired = connection.execute(
                "SELECT * FROM desired_deployments WHERE deployment_instance_id = ?",
                (str(command.deployment_instance_id),),
            ).fetchone()
            if desired is None:
                raise RunnerStateDurabilityError(
                    "engine lifecycle requires a durable desired command"
                )
            self._require_desired_authority(desired, command)
            applied = connection.execute(
                "SELECT * FROM applied_deployments WHERE deployment_instance_id = ?",
                (str(command.deployment_instance_id),),
            ).fetchone()
            lease = connection.execute(
                "SELECT * FROM command_in_progress_lease WHERE deployment_instance_id = ?",
                (str(command.deployment_instance_id),),
            ).fetchone()
            last_running = connection.execute(
                """
                SELECT generation, command_fingerprint FROM runner_last_running_generation
                WHERE deployment_instance_id = ?
                """,
                (str(command.deployment_instance_id),),
            ).fetchone()
            pending_reap = connection.execute(
                """
                SELECT 1 FROM runner_stop_pending_reap
                WHERE deployment_instance_id = ? AND generation = ? AND command_fingerprint = ?
                """,
                (
                    str(command.deployment_instance_id),
                    command.generation,
                    verified.command_fingerprint,
                ),
            ).fetchone()
        applied_matches = applied is not None and (
            int(applied["generation"]) == command.generation
            and applied["command_fingerprint"] == verified.command_fingerprint
        )
        lease_matches = lease is not None and (
            int(lease["generation"]) == command.generation
            and lease["command_fingerprint"] == verified.command_fingerprint
        )
        restart_count = 0
        if applied_matches:
            restart_count = int(applied["restart_count"])
        if lease_matches:
            restart_count = max(restart_count, int(lease["restart_count"]))
        return EngineLifecycleDurableState(
            desired_status=str(desired["desired_status"]),
            # The instance's applied generation whichever command applied it, so a
            # replacement can see the earlier generation it has to stop. The fields
            # below describe that row only when it is this command's.
            applied_generation=int(applied["generation"]) if applied is not None else None,
            applied_command_fingerprint=(
                str(applied["command_fingerprint"]) if applied_matches else None
            ),
            engine_handle=(
                str(applied["engine_handle"])
                if applied_matches and applied["engine_handle"] is not None
                else None
            ),
            observed_status=(str(applied["observed_status"]) if applied_matches else None),
            restart_count=restart_count,
            stop_reap_pending=pending_reap is not None,
            in_progress_before=lease_matches,
            last_applied_is_running=(
                applied is not None
                and last_running is not None
                and int(applied["generation"]) == int(last_running["generation"])
                and applied["command_fingerprint"] == last_running["command_fingerprint"]
            ),
            quarantine_reason=(
                str(desired["quarantine_reason"])
                if desired["quarantine_reason"] is not None
                else (
                    str(applied["quarantine_reason"])
                    if applied_matches and applied["quarantine_reason"] is not None
                    else None
                )
            ),
        )

    async def record_engine_restart(
        self,
        *,
        delivery_id: str,
        verified: VerifiedRunnerCommand,
        reason_code: str,
        lease_until_ns: int,
        runner_restarted: bool = False,
    ) -> int:
        """Record that the engine is started again, and return how often it has been.

        ``runner_restarted``: because the runner itself was. Such a restart is not counted
        where a person had announced it.
        """
        return await asyncio.to_thread(
            self._record_engine_restart,
            delivery_id,
            verified,
            reason_code,
            lease_until_ns,
            runner_restarted,
        )

    def _record_engine_restart(
        self,
        delivery_id: str,
        verified: VerifiedRunnerCommand,
        reason_code: str,
        lease_until_ns: int,
        runner_restarted: bool,
    ) -> int:
        from custos.core.planned_restart import take

        if type(lease_until_ns) is not int or lease_until_ns <= time.time_ns():
            raise RunnerStateDurabilityError("engine restart lease must expire in the future")
        delivery = _non_empty(delivery_id, "delivery_id")
        reason = _non_empty(reason_code, "reason_code")
        command = verified.command
        connection = self._outbox._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            desired = connection.execute(
                "SELECT * FROM desired_deployments WHERE deployment_instance_id = ?",
                (str(command.deployment_instance_id),),
            ).fetchone()
            if desired is None:
                raise RunnerStateDurabilityError(
                    "engine restart requires a durable desired command"
                )
            self._require_desired_authority(desired, command)
            _require_not_superseded(
                desired, verified, "engine restart belongs to a superseded command"
            )
            if desired["command_fingerprint"] != verified.command_fingerprint:
                raise RunnerStateDurabilityError(
                    "engine restart differs from the durable command fingerprint"
                )
            applied = connection.execute(
                """SELECT restart_count FROM applied_deployments
                   WHERE deployment_instance_id = ? AND generation = ?
                     AND command_fingerprint = ?""",
                (
                    str(command.deployment_instance_id),
                    command.generation,
                    verified.command_fingerprint,
                ),
            ).fetchone()
            spent = 1
            if runner_restarted and take(
                self,
                connection,
                self._authority_resolver(verified),
                verified.command_fingerprint,
            ):
                spent, reason = 0, f"planned:{reason}"
            next_count = (int(applied["restart_count"]) if applied is not None else 0) + spent
            connection.execute(
                """
                INSERT INTO command_in_progress_lease (
                    deployment_instance_id, delivery_id, generation,
                    command_fingerprint, lease_until_ns, restart_count,
                    last_reason_code, updated_at_ns
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(deployment_instance_id) DO UPDATE SET
                    delivery_id = excluded.delivery_id,
                    generation = excluded.generation,
                    command_fingerprint = excluded.command_fingerprint,
                    lease_until_ns = excluded.lease_until_ns,
                    restart_count = CASE
                        WHEN command_in_progress_lease.generation = excluded.generation
                          AND command_in_progress_lease.command_fingerprint
                              = excluded.command_fingerprint
                        THEN MAX(
                          command_in_progress_lease.restart_count + ?, excluded.restart_count
                        )
                        ELSE excluded.restart_count END,
                    last_reason_code = excluded.last_reason_code,
                    updated_at_ns = excluded.updated_at_ns
                """,
                (
                    str(command.deployment_instance_id),
                    delivery,
                    command.generation,
                    verified.command_fingerprint,
                    lease_until_ns,
                    next_count,
                    reason,
                    time.time_ns(),
                    spent,
                ),
            )
            connection.execute(
                """
                UPDATE applied_deployments
                SET observed_status = 'degraded', quarantine_reason = ?, updated_at_ns = ?
                WHERE deployment_instance_id = ? AND generation = ?
                  AND command_fingerprint = ?
                """,
                (
                    reason,
                    time.time_ns(),
                    str(command.deployment_instance_id),
                    command.generation,
                    verified.command_fingerprint,
                ),
            )
            row = connection.execute(
                """
                SELECT restart_count FROM command_in_progress_lease
                WHERE deployment_instance_id = ?
                """,
                (str(command.deployment_instance_id),),
            ).fetchone()
            connection.commit()
            if row is None:
                raise RunnerStateDurabilityError("engine restart counter was not persisted")
            return int(row["restart_count"])
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    async def record_artifact_activation(
        self,
        *,
        verified: VerifiedRunnerCommand,
        activation_id: str,
        artifact_identity_digest: str,
        artifact_authority_digest: str,
    ) -> None:
        await asyncio.to_thread(
            self._record_artifact_activation,
            verified,
            activation_id,
            artifact_identity_digest,
            artifact_authority_digest,
        )

    def _record_artifact_activation(
        self,
        verified: VerifiedRunnerCommand,
        activation_id: str,
        artifact_identity_digest: str,
        artifact_authority_digest: str,
    ) -> None:
        _state_digest(artifact_identity_digest, "artifact_identity_digest")
        _state_digest(artifact_authority_digest, "artifact_authority_digest")
        command = verified.command
        with self._outbox._connect() as connection:
            desired = connection.execute(
                "SELECT * FROM desired_deployments WHERE deployment_instance_id = ?",
                (str(command.deployment_instance_id),),
            ).fetchone()
            if desired is None or desired["command_fingerprint"] != verified.command_fingerprint:
                raise RunnerStateDurabilityError(
                    "artifact activation requires the current desired command"
                )
            connection.execute(
                """
                INSERT INTO artifact_activation (
                    activation_id, deployment_instance_id, deployment_spec_id,
                    deployment_spec_digest, generation, artifact_identity_digest,
                    artifact_authority_digest, state, activated_at_ns, updated_at_ns
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
                ON CONFLICT(activation_id) DO UPDATE SET
                    state = 'active', quarantine_reason = NULL,
                    updated_at_ns = excluded.updated_at_ns
                """,
                (
                    _non_empty(activation_id, "activation_id"),
                    str(command.deployment_instance_id),
                    str(command.deployment_spec_id),
                    command.deployment_spec_digest,
                    command.generation,
                    artifact_identity_digest,
                    artifact_authority_digest,
                    time.time_ns(),
                    time.time_ns(),
                ),
            )

    async def record_verified_runner_safety_policy(
        self, verified: VerifiedRunnerSafetyPolicy
    ) -> RunnerPolicyCommitResult:
        """Record one verified policy unless a later revision of it is already recorded.

        A runner can miss revisions: it was off, or they arrived out of order. A later
        revision states every limit in full, so it is recorded without the ones in between.
        """

        return await asyncio.to_thread(self._record_verified_runner_safety_policy, verified)

    def _record_verified_runner_safety_policy(
        self, verified: VerifiedRunnerSafetyPolicy
    ) -> RunnerPolicyCommitResult:
        if not isinstance(verified, VerifiedRunnerSafetyPolicy):
            raise RunnerStateAuthorityError("runner policy must be signature verified")
        policy = verified.policy
        if policy.tenant_id != self._tenant_id:
            raise RunnerStateAuthorityError("runner policy tenant differs from store authority")
        if policy.runner_id != self._runner_id:
            raise RunnerStateAuthorityError("runner policy runner differs from store authority")

        connection = self._outbox._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            head = connection.execute(
                """
                SELECT * FROM runner_cap_policy_head
                WHERE tenant_scope = ? AND trading_mode = ? AND runner_id = ?
                """,
                (self._tenant_id, policy.trading_mode, str(self._runner_id)),
            ).fetchone()
            recorded_revision = int(head["policy_revision"]) if head is not None else None

            def unchanged(
                decision: RunnerPolicyIdentityDecision, reason_code: str | None = None
            ) -> RunnerPolicyCommitResult:
                return RunnerPolicyCommitResult(
                    decision=decision,
                    committed=False,
                    policy_id=policy.policy_id,
                    policy_digest=policy.policy_digest,
                    recorded_revision=recorded_revision,
                    reason_code=reason_code,
                )

            if head is not None:
                if policy.revision < int(head["policy_revision"]):
                    connection.rollback()
                    return unchanged(RunnerPolicyIdentityDecision.SUPERSEDED)
                if (
                    policy.revision == int(head["policy_revision"])
                    and policy.policy_digest == head["policy_digest"]
                ):
                    connection.rollback()
                    return unchanged(RunnerPolicyIdentityDecision.IDEMPOTENT)
                conflict = self._runner_policy_conflict(connection, head, policy)
                if conflict is not None:
                    self._latch_runner_policy_conflict(connection, head, policy)
                    connection.commit()
                    return unchanged(RunnerPolicyIdentityDecision.CONFLICT, conflict)

            previous = policy.previous
            effective_at_ns = int(policy.effective_at.timestamp() * 1_000_000_000)
            expires_at_ns = int(policy.expires_at.timestamp() * 1_000_000_000)
            consumed_at_ns = time.time_ns()
            connection.execute(
                """
                INSERT INTO runner_cap_policy (
                    policy_id, policy_revision, policy_digest,
                    tenant_scope, trading_mode, runner_id, previous_policy_id,
                    previous_policy_revision, previous_policy_digest, settlement_currency,
                    max_order_notional, max_notional, effective_at_ns,
                    expires_at_ns, policy_status, signer_key_id,
                    signature_profile, exact_subject, fingerprint,
                    verified_event_bytes_digest, exact_event_bytes, signed_policy,
                    policy_json, consumed_at_ns
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(policy.policy_id),
                    policy.revision,
                    policy.policy_digest,
                    self._tenant_id,
                    policy.trading_mode,
                    str(self._runner_id),
                    str(previous.policy_id) if previous is not None else None,
                    previous.revision if previous is not None else None,
                    previous.policy_digest if previous is not None else None,
                    policy.settlement_currency,
                    policy.max_order_notional,
                    policy.max_total_notional,
                    effective_at_ns,
                    expires_at_ns,
                    policy.status,
                    verified.signature_key_id,
                    "crucible-domain-event-v1-exact-bytes",
                    verified.exact_subject,
                    verified.fingerprint,
                    verified.verified_event_bytes_sha256,
                    verified.exact_event_bytes,
                    verified.exact_signed_envelope_bytes,
                    policy.model_dump_json(),
                    consumed_at_ns,
                ),
            )
            connection.execute(
                """
                INSERT INTO runner_cap_policy_head (
                    tenant_scope, trading_mode, runner_id, policy_id,
                    policy_revision, policy_digest, updated_at_ns
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tenant_scope, trading_mode, runner_id) DO UPDATE SET
                    policy_id = excluded.policy_id,
                    policy_revision = excluded.policy_revision,
                    policy_digest = excluded.policy_digest,
                    updated_at_ns = excluded.updated_at_ns
                """,
                (
                    self._tenant_id,
                    policy.trading_mode,
                    str(self._runner_id),
                    str(policy.policy_id),
                    policy.revision,
                    policy.policy_digest,
                    consumed_at_ns,
                ),
            )
            self._lift_runner_risk(
                connection,
                {
                    "tenant_scope": self._tenant_id,
                    "trading_mode": policy.trading_mode,
                    "runner_id": str(self._runner_id),
                },
                {_POLICY_CONFLICT_LATCH},
                consumed_at_ns,
            )
            connection.commit()
            return RunnerPolicyCommitResult(
                decision=RunnerPolicyIdentityDecision.NEWER,
                committed=True,
                policy_id=policy.policy_id,
                policy_digest=policy.policy_digest,
                recorded_revision=recorded_revision,
            )
        except RunnerFactError:
            connection.rollback()
            raise
        except (sqlite3.Error, TypeError, ValueError) as exc:
            connection.rollback()
            raise RunnerStateDurabilityError(
                f"verified runner policy transaction failed: {type(exc).__name__}"
            ) from exc
        finally:
            connection.close()

    @staticmethod
    def _runner_policy_conflict(
        connection: sqlite3.Connection,
        head: Mapping[str, Any],
        policy: RunnerAggregateCapPolicyV1,
    ) -> str | None:
        """Why a policy that is not older than the recorded one cannot follow it."""

        head_revision = int(head["policy_revision"])
        if policy.revision == head_revision:
            return "same_revision_differs"
        if (
            connection.execute(
                "SELECT 1 FROM runner_cap_policy WHERE policy_id = ?", (str(policy.policy_id),)
            ).fetchone()
            is not None
        ):
            return "policy_id_reused"
        currency = connection.execute(
            "SELECT settlement_currency FROM runner_cap_policy WHERE policy_id = ?",
            (head["policy_id"],),
        ).fetchone()
        if currency is None or currency["settlement_currency"] != policy.settlement_currency:
            return "settlement_currency_differs"
        previous = policy.previous
        if policy.revision == head_revision + 1 and (
            previous is None
            or str(previous.policy_id) != head["policy_id"]
            or previous.policy_digest != head["policy_digest"]
        ):
            return "predecessor_differs"
        return None

    def _latch_runner_policy_conflict(
        self,
        connection: sqlite3.Connection,
        head: Mapping[str, Any],
        policy: RunnerAggregateCapPolicyV1,
    ) -> None:
        """Stop orders that add risk. Reducing, cancelling and stopping do not read this.

        A latch taken for another reason stands beside it: a later policy lifts this one,
        and must not lift that one.
        """
        self._latch_runner_risk(
            connection,
            head,
            reason_code=_POLICY_CONFLICT_LATCH,
            source_event_id=policy.policy_digest,
            recorded_at_ns=time.time_ns(),
        )

    async def load_effective_runner_safety_policy(
        self, trading_mode: str, *, now: datetime | None = None
    ) -> DurableRunnerSafetyPolicy:
        return await asyncio.to_thread(
            self._load_effective_runner_safety_policy,
            trading_mode,
            now or datetime.now(UTC),
        )

    def _load_effective_runner_safety_policy(
        self, trading_mode: str, now: datetime
    ) -> DurableRunnerSafetyPolicy:
        if now.tzinfo is None:
            raise RunnerStateAuthorityError("runner policy evaluation time must be timezone aware")
        durable = self._load_recorded_runner_safety_policy(trading_mode)
        policy = durable.policy
        if policy.status != "active":
            raise RunnerStateAuthorityError("verified runner policy is not active")
        if now < policy.effective_at:
            raise RunnerStateAuthorityError("verified runner policy is not effective")
        if now >= policy.expires_at:
            raise RunnerStateAuthorityError("verified runner policy is expired")
        return durable

    async def load_recorded_runner_safety_policy(
        self, trading_mode: str
    ) -> DurableRunnerSafetyPolicy:
        """Read verified ledger identity without asserting current order authority."""
        return await asyncio.to_thread(self._load_recorded_runner_safety_policy, trading_mode)

    def _load_recorded_runner_safety_policy(self, trading_mode: str) -> DurableRunnerSafetyPolicy:
        if trading_mode not in {"sandbox", "testnet", "live"}:
            raise RunnerStateAuthorityError("runner policy trading mode is invalid")
        with self._outbox._connect() as connection:
            row = connection.execute(
                """
                SELECT policy.* FROM runner_cap_policy_head AS head
                JOIN runner_cap_policy AS policy ON policy.policy_id = head.policy_id
                WHERE head.tenant_scope = ? AND head.trading_mode = ? AND head.runner_id = ?
                """,
                (self._tenant_id, trading_mode, str(self._runner_id)),
            ).fetchone()
        if row is None:
            raise RunnerStateAuthorityError("verified runner policy is missing")
        policy = RunnerAggregateCapPolicyV1.model_validate_json(str(row["policy_json"]))
        exact_event_bytes = bytes(row["exact_event_bytes"])
        if _sha256_hex(exact_event_bytes) != row["verified_event_bytes_digest"]:
            raise RunnerStateDurabilityError("verified runner policy event bytes changed on disk")
        return DurableRunnerSafetyPolicy(
            policy=policy,
            exact_subject=str(row["exact_subject"]),
            exact_event_bytes=exact_event_bytes,
            exact_signed_envelope_bytes=bytes(row["signed_policy"]),
            signature_key_id=str(row["signer_key_id"]),
            fingerprint=str(row["fingerprint"]),
            verified_event_bytes_sha256=str(row["verified_event_bytes_digest"]),
        )

    def papertrade_risk_policy_deadline_ns(
        self,
        authority: EngineLifecycleAuthority,
        policy_id: UUID,
        positions: Mapping[str, tuple[str, str, Decimal]],
    ) -> int:
        """Check the Native position book against the current signed policy ledger."""
        instance = str(authority.deployment_instance_id)
        control = self._outbox._opening_control
        if control.connection is None or not control.connection.in_transaction:
            raise RunnerStateAuthorityError("Papertrade risk requires current dispatch control")
        with self._outbox.scoped_connection(instance=instance) as connection:
            self._opening_gate_state(connection, authority)
            policy = self._reservation_policy(
                connection, str(policy_id), deployment_instance_id=instance
            )
            self._require_runner_risk_unlatched(connection, policy)
            rows = connection.execute(
                """
                SELECT lot.position_id, lot.instrument_id, lot.side, reservation.filled_quantity
                FROM order_reservation AS reservation
                LEFT JOIN runner_position_exposure_lot AS lot
                  ON lot.deployment_instance_id = reservation.deployment_instance_id
                 AND lot.client_order_id = reservation.client_order_id
                WHERE reservation.deployment_instance_id = ?
                  AND reservation.filled_quantity != '0'
                """,
                (instance,),
            )
            quantities = dict.fromkeys(positions, Decimal(0))
            for row in rows:
                position = positions.get(row["position_id"])
                quantity = Decimal(row["filled_quantity"])
                if not quantity:
                    continue
                if (
                    position is None
                    or position[:2] != (row["instrument_id"], row["side"])
                    or not quantity.is_finite()
                    or quantity < 0
                ):
                    raise RunnerStateAuthorityError("Papertrade position has no matching risk lot")
                quantities[row["position_id"]] += quantity
            if any(quantities[key] != position[2] for key, position in positions.items()):
                raise RunnerStateAuthorityError("Papertrade risk lots differ from Native positions")
            return int(policy["expires_at_ns"])

    async def reserve_order_notional(
        self,
        *,
        event_id: str,
        deployment_instance_id: UUID,
        client_order_id: str,
        policy_id: UUID,
        requested_notional: Decimal,
    ) -> OrderReservationSnapshot:
        return await asyncio.to_thread(
            self._reserve_order_notional,
            event_id,
            deployment_instance_id,
            client_order_id,
            policy_id,
            requested_notional,
        )

    def load_breaker_state_sync(
        self, deployment_instance_id: UUID | str
    ) -> DurableBreakerState | None:
        return self._outbox.load_breaker_state_sync(deployment_instance_id)

    def record_breaker_state_sync(
        self,
        *,
        deployment_instance_id: UUID | str,
        peak_equity: Decimal,
        frozen: bool,
        reason_code: str | None,
    ) -> None:
        self._outbox.record_breaker_state_sync(
            deployment_instance_id=deployment_instance_id,
            peak_equity=peak_equity,
            frozen=frozen,
            reason_code=reason_code,
        )

    def release_breaker_sync(
        self,
        *,
        deployment_instance_id: UUID | str,
        operator: str,
        reason: str,
    ) -> DurableBreakerState:
        return self._outbox.release_breaker_sync(
            deployment_instance_id=deployment_instance_id,
            operator=operator,
            reason=reason,
        )

    def reserve_order_notional_sync(
        self,
        *,
        event_id: str,
        deployment_instance_id: UUID,
        client_order_id: str,
        policy_id: UUID,
        requested_notional: Decimal,
    ) -> OrderReservationSnapshot:
        """Commit from Nautilus' synchronous execution callback before dispatch."""

        return self._reserve_order_notional(
            event_id,
            deployment_instance_id,
            client_order_id,
            policy_id,
            requested_notional,
        )

    def _reserve_order_notional(
        self,
        event_id: str,
        deployment_instance_id: UUID,
        client_order_id: str,
        policy_id: UUID,
        requested_notional: Decimal,
    ) -> OrderReservationSnapshot:
        instance = _uuid(deployment_instance_id, "deployment_instance_id")
        order = _non_empty(client_order_id, "client_order_id")
        policy = _uuid(policy_id, "policy_id")
        requested = Decimal(_decimal(requested_notional, "requested_notional", positive=True))
        payload = {
            "event_kind": "reserve",
            "deployment_instance_id": instance,
            "client_order_id": order,
            "policy_id": policy,
            "requested_notional": _decimal(requested, "requested_notional"),
        }
        with self._outbox.scoped_connection(instance=instance, write=True) as connection:
            replay = self._reservation_event_replay(connection, event_id, payload)
            if replay is not None:
                return self._reservation_from_document(replay)
            policy_row = self._reservation_policy(
                connection,
                policy,
                deployment_instance_id=instance,
            )
            self._require_runner_risk_unlatched(connection, policy_row)
            exposure = self._runner_exposure(connection, policy_row)
            breach = notional_limit_breach(
                requested,
                exposure.total_exposure + requested,
                Decimal(str(policy_row["max_order_notional"])),
                exposure.max_total_notional,
            )
            if breach == "per_order":
                raise RunnerStateAuthorityError("runner policy per-order cap exceeded")
            existing = connection.execute(
                """
                SELECT 1 FROM order_reservation
                WHERE deployment_instance_id = ? AND client_order_id = ?
                """,
                (instance, order),
            ).fetchone()
            if existing is not None:
                raise RunnerStateAuthorityError("client order reservation already exists")
            if breach == "aggregate":
                raise RunnerStateAuthorityError("runner aggregate cap exceeded")
            recorded_at_ns = time.time_ns()
            connection.execute(
                """
                INSERT INTO order_reservation (
                    deployment_instance_id, client_order_id, policy_id,
                    reserved_notional, filled_exposure, filled_quantity,
                    state, updated_at_ns
                ) VALUES (?, ?, ?, ?, '0', '0', 'reserved', ?)
                """,
                (
                    instance,
                    order,
                    policy,
                    _decimal(requested, "requested_notional"),
                    recorded_at_ns,
                ),
            )
            snapshot = OrderReservationSnapshot(
                deployment_instance_id=UUID(instance),
                client_order_id=order,
                policy_id=UUID(policy),
                reserved_notional=requested,
                filled_exposure=Decimal("0"),
                filled_quantity=Decimal("0"),
                state="reserved",
            )
            self._record_reservation_event(
                connection, event_id, payload, policy, snapshot, recorded_at_ns
            )
            return snapshot

    async def replace_order_reservation(
        self,
        *,
        event_id: str,
        deployment_instance_id: UUID,
        client_order_id: str,
        new_reserved_notional: Decimal,
    ) -> OrderReservationSnapshot:
        return await asyncio.to_thread(
            self._replace_order_reservation,
            event_id,
            deployment_instance_id,
            client_order_id,
            new_reserved_notional,
        )

    def replace_order_reservation_sync(
        self,
        *,
        event_id: str,
        deployment_instance_id: UUID,
        client_order_id: str,
        new_reserved_notional: Decimal,
    ) -> OrderReservationSnapshot:
        return self._replace_order_reservation(
            event_id,
            deployment_instance_id,
            client_order_id,
            new_reserved_notional,
        )

    def _replace_order_reservation(
        self,
        event_id: str,
        deployment_instance_id: UUID,
        client_order_id: str,
        new_reserved_notional: Decimal,
    ) -> OrderReservationSnapshot:
        instance = _uuid(deployment_instance_id, "deployment_instance_id")
        order = _non_empty(client_order_id, "client_order_id")
        new_reserved = Decimal(_decimal(new_reserved_notional, "new_reserved_notional"))
        payload = {
            "event_kind": "replace",
            "deployment_instance_id": instance,
            "client_order_id": order,
            "new_reserved_notional": _decimal(new_reserved, "new_reserved_notional"),
        }
        with self._outbox.scoped_connection(instance=instance, write=True) as connection:
            replay = self._reservation_event_replay(connection, event_id, payload)
            if replay is not None:
                return self._reservation_from_document(replay)
            row = self._reservation_row(connection, instance, order)
            reservation_policy = self._reservation_policy(
                connection,
                str(row["policy_id"]),
                deployment_instance_id=instance,
                require_current=False,
            )
            policy_row = self._current_policy_for_scope(connection, reservation_policy)
            filled = Decimal(str(row["filled_exposure"]))
            exposure = self._runner_exposure(connection, policy_row)
            old_reserved = Decimal(str(row["reserved_notional"]))
            breach = notional_limit_breach(
                filled + new_reserved,
                exposure.total_exposure - old_reserved + new_reserved,
                Decimal(str(policy_row["max_order_notional"])),
                exposure.max_total_notional,
            )
            if breach == "per_order":
                raise RunnerStateAuthorityError("runner policy per-order cap exceeded")
            if new_reserved > old_reserved:
                self._require_runner_risk_unlatched(connection, policy_row)
            if breach == "aggregate":
                raise RunnerStateAuthorityError("runner aggregate cap exceeded")
            if new_reserved > 0:
                state = "partially_filled" if filled > 0 else "reserved"
            else:
                state = "filled" if filled > 0 else "released"
            recorded_at_ns = time.time_ns()
            connection.execute(
                """
                UPDATE order_reservation
                SET reserved_notional = ?, state = ?, updated_at_ns = ?
                WHERE deployment_instance_id = ? AND client_order_id = ?
                """,
                (
                    _decimal(new_reserved, "new_reserved_notional"),
                    state,
                    recorded_at_ns,
                    instance,
                    order,
                ),
            )
            snapshot = self._reservation_snapshot(
                row, reserved=new_reserved, filled=filled, state=state
            )
            self._record_reservation_event(
                connection,
                event_id,
                payload,
                str(row["policy_id"]),
                snapshot,
                recorded_at_ns,
            )
            return snapshot

    async def release_order_reservation(
        self,
        *,
        event_id: str,
        deployment_instance_id: UUID,
        client_order_id: str,
        reason: Literal["rejected", "canceled"],
    ) -> OrderReservationSnapshot:
        return await asyncio.to_thread(
            self._release_order_reservation,
            event_id,
            deployment_instance_id,
            client_order_id,
            reason,
        )

    def release_order_reservation_sync(
        self,
        *,
        event_id: str,
        deployment_instance_id: UUID,
        client_order_id: str,
        reason: Literal["rejected", "canceled"],
    ) -> OrderReservationSnapshot:
        return self._release_order_reservation(
            event_id,
            deployment_instance_id,
            client_order_id,
            reason,
        )

    def _release_order_reservation(
        self,
        event_id: str,
        deployment_instance_id: UUID,
        client_order_id: str,
        reason: str,
    ) -> OrderReservationSnapshot:
        if reason not in {"rejected", "canceled"}:
            raise RunnerStateAuthorityError("reservation release reason is invalid")
        instance = _uuid(deployment_instance_id, "deployment_instance_id")
        order = _non_empty(client_order_id, "client_order_id")
        payload = {
            "event_kind": "release",
            "deployment_instance_id": instance,
            "client_order_id": order,
            "reason": reason,
        }
        with self._outbox.scoped_connection(instance=instance, write=True) as connection:
            replay = self._reservation_event_replay(connection, event_id, payload)
            if replay is not None:
                return self._reservation_from_document(replay)
            row = self._reservation_row(connection, instance, order)
            self._reservation_policy(
                connection,
                str(row["policy_id"]),
                deployment_instance_id=instance,
                require_current=False,
            )
            filled = Decimal(str(row["filled_exposure"]))
            state = "filled" if filled > 0 else "released"
            recorded_at_ns = time.time_ns()
            connection.execute(
                """
                UPDATE order_reservation
                SET reserved_notional = '0', state = ?, updated_at_ns = ?
                WHERE deployment_instance_id = ? AND client_order_id = ?
                """,
                (state, recorded_at_ns, instance, order),
            )
            snapshot = self._reservation_snapshot(
                row, reserved=Decimal("0"), filled=filled, state=state
            )
            self._record_reservation_event(
                connection,
                event_id,
                payload,
                str(row["policy_id"]),
                snapshot,
                recorded_at_ns,
            )
            return snapshot

    async def record_order_fill(
        self,
        *,
        event_id: str,
        deployment_instance_id: UUID,
        client_order_id: str,
        fill_notional: Decimal,
        fill_quantity: Decimal,
        position_id: str | None = None,
        instrument_id: str | None = None,
        side: str | None = None,
    ) -> OrderReservationSnapshot:
        return await asyncio.to_thread(
            self._record_order_fill,
            event_id,
            deployment_instance_id,
            client_order_id,
            fill_notional,
            fill_quantity,
            position_id,
            instrument_id,
            side,
        )

    def _reservation_after_fill(
        self,
        reserved: Decimal,
        fill: Decimal,
        quantity: Decimal,
        leaves: Decimal | None,
        *,
        client_order_id: str,
    ) -> Decimal:
        """What is still set aside once this fill is applied.

        Before this fill the order had ``leaves + quantity`` units waiting and
        ``reserved`` set aside for them, so the share belonging to the units that
        just traded is released whatever price they got. That makes the leftover
        zero exactly when the order has nothing left to fill -- which is the only
        moment a price improvement can be told apart from a partial fill.

        When the caller cannot report the unfilled quantity the reservation can
        only be cut by notional. That over-reserves a price improvement until the
        order is cancelled or rejected; it is the safe direction for a cap, but it
        does not clear itself.
        """
        remaining = remaining_order_reservation(reserved, fill, quantity, leaves)
        if leaves is None and remaining > 0:
            _log.warning(
                "order_reservation_unfilled_quantity_unknown",
                client_order_id=client_order_id,
                retained_notional=str(remaining),
            )
        return remaining

    def record_order_fill_sync(
        self,
        *,
        event_id: str,
        deployment_instance_id: UUID,
        client_order_id: str,
        fill_notional: Decimal,
        fill_quantity: Decimal,
        position_id: str | None = None,
        instrument_id: str | None = None,
        side: str | None = None,
        leaves_quantity: Decimal | None = None,
    ) -> OrderReservationSnapshot:
        """Apply one venue fill to the durable reservation.

        ``leaves_quantity`` is the order's still-unfilled quantity after this fill.
        With it the reservation is given back in proportion to the quantity that
        traded, so an order filled below its quoted price keeps nothing reserved
        once its last unit trades. Without it the reservation can only be reduced
        by notional, which over-reserves the price difference until the order is
        cancelled or rejected -- safe for a cap, but it never clears on a full fill.
        """
        return self._record_order_fill(
            event_id,
            deployment_instance_id,
            client_order_id,
            fill_notional,
            fill_quantity,
            position_id,
            instrument_id,
            side,
            leaves_quantity,
        )

    def _record_order_fill(
        self,
        event_id: str,
        deployment_instance_id: UUID,
        client_order_id: str,
        fill_notional: Decimal,
        fill_quantity: Decimal,
        position_id: str | None,
        instrument_id: str | None,
        side: str | None,
        leaves_quantity: Decimal | None = None,
    ) -> OrderReservationSnapshot:
        instance = _uuid(deployment_instance_id, "deployment_instance_id")
        order = _non_empty(client_order_id, "client_order_id")
        fill = Decimal(_decimal(fill_notional, "fill_notional", positive=True))
        quantity = Decimal(_decimal(fill_quantity, "fill_quantity", positive=True))
        leaves = (
            None
            if leaves_quantity is None
            else Decimal(_decimal(leaves_quantity, "leaves_quantity"))
        )
        if leaves is not None and leaves < 0:
            raise RunnerStateAuthorityError("leaves_quantity cannot be negative")
        payload = {
            "event_kind": "fill",
            "deployment_instance_id": instance,
            "client_order_id": order,
            "fill_notional": _decimal(fill, "fill_notional"),
            "fill_quantity": _decimal(quantity, "fill_quantity"),
            "position_id": position_id,
            "instrument_id": instrument_id,
            "side": side,
            "leaves_quantity": None if leaves is None else _decimal(leaves, "leaves_quantity"),
        }
        with self._outbox.scoped_connection(instance=instance, write=True) as connection:
            replay = self._reservation_event_replay(connection, event_id, payload)
            if replay is not None:
                return self._reservation_from_document(replay)
            row = self._reservation_row(connection, instance, order)
            reservation_policy = self._reservation_policy(
                connection,
                str(row["policy_id"]),
                deployment_instance_id=instance,
                require_current=False,
            )
            # Expiry governs new intent admission, never an already executed fill.
            policy_row = self._current_policy_for_scope(
                connection, reservation_policy, require_admission=False
            )
            reserved = Decimal(str(row["reserved_notional"]))
            opening_quantity = quantity
            opening_notional = fill
            position: str | None = None
            instrument: str | None = None
            normalized_side: str | None = None
            if position_id is not None:
                position = _non_empty(position_id, "position_id")
                instrument = _non_empty(instrument_id, "instrument_id")
                normalized_side = _non_empty(side, "side").lower().split(".")[-1]
                if normalized_side not in {"buy", "sell"}:
                    raise RunnerStateAuthorityError("fill side is invalid")
                opposite = "sell" if normalized_side == "buy" else "buy"
                opposite_rows = connection.execute(
                    """
                    SELECT reservation.* FROM runner_position_exposure_lot AS lot
                    JOIN order_reservation AS reservation
                      ON reservation.deployment_instance_id = lot.deployment_instance_id
                     AND reservation.client_order_id = lot.client_order_id
                    WHERE lot.deployment_instance_id = ? AND lot.position_id = ?
                      AND lot.instrument_id = ? AND lot.side = ?
                      AND CAST(reservation.filled_quantity AS NUMERIC) > 0
                    ORDER BY lot.opened_at_ns, lot.client_order_id
                    """,
                    (instance, position, instrument, opposite),
                ).fetchall()
                closing_quantity = min(
                    quantity,
                    sum(
                        (Decimal(str(item["filled_quantity"])) for item in opposite_rows),
                        Decimal("0"),
                    ),
                )
                reductions = allocate_fifo_cost(
                    tuple(
                        PositionCostLot(
                            str(item["client_order_id"]),
                            Decimal(str(item["filled_quantity"])),
                            Decimal(str(item["filled_exposure"])),
                        )
                        for item in opposite_rows
                    ),
                    closing_quantity,
                )
                opposite_by_id = {str(item["client_order_id"]): item for item in opposite_rows}
                for reduction in reductions:
                    opposite_row = opposite_by_id[reduction.lot_id]
                    opposite_quantity = Decimal(str(opposite_row["filled_quantity"]))
                    allocated = reduction.quantity
                    opposite_filled = Decimal(str(opposite_row["filled_exposure"]))
                    released = reduction.cost
                    remaining_opposite_quantity = opposite_quantity - allocated
                    remaining_opposite_filled = opposite_filled - released
                    opposite_reserved = Decimal(str(opposite_row["reserved_notional"]))
                    opposite_state = (
                        "partially_filled"
                        if opposite_reserved > 0
                        else ("filled" if remaining_opposite_filled > 0 else "closed")
                    )
                    connection.execute(
                        """
                        UPDATE order_reservation
                        SET filled_exposure = ?, filled_quantity = ?, state = ?, updated_at_ns = ?
                        WHERE deployment_instance_id = ? AND client_order_id = ?
                        """,
                        (
                            _decimal(remaining_opposite_filled, "filled_exposure"),
                            _decimal(remaining_opposite_quantity, "filled_quantity"),
                            opposite_state,
                            time.time_ns(),
                            instance,
                            opposite_row["client_order_id"],
                        ),
                    )
                    self._adjust_exposure_checkpoint(
                        connection,
                        str(opposite_row["policy_id"]),
                        -released,
                        time.time_ns(),
                        source_digest=self._reservation_event_fingerprint(payload),
                    )
                opening_quantity = quantity - closing_quantity
                opening_notional = (
                    Decimal("0") if opening_quantity == 0 else fill * opening_quantity / quantity
                )
            filled = Decimal(str(row["filled_exposure"])) + opening_notional
            filled_quantity = Decimal(str(row["filled_quantity"])) + opening_quantity
            exposure = self._runner_exposure(connection, policy_row)
            remaining = self._reservation_after_fill(
                reserved, fill, quantity, leaves, client_order_id=order
            )
            settled_total = exposure.total_exposure + opening_notional - (reserved - remaining)
            breach = notional_limit_breach(
                filled,
                settled_total,
                Decimal(str(policy_row["max_order_notional"])),
                exposure.max_total_notional,
            )
            state = (
                "partially_filled"
                if remaining > 0
                else ("filled" if filled_quantity > 0 else "closed")
            )
            recorded_at_ns = time.time_ns()
            connection.execute(
                """
                UPDATE order_reservation
                SET reserved_notional = ?, filled_exposure = ?, filled_quantity = ?,
                    state = ?, updated_at_ns = ?
                WHERE deployment_instance_id = ? AND client_order_id = ?
                """,
                (
                    _decimal(remaining, "remaining_reservation"),
                    _decimal(filled, "filled_exposure"),
                    _decimal(filled_quantity, "filled_quantity"),
                    state,
                    recorded_at_ns,
                    instance,
                    order,
                ),
            )
            if position is not None and opening_quantity > 0:
                connection.execute(
                    """
                    INSERT INTO runner_position_exposure_lot (
                        deployment_instance_id, position_id, client_order_id,
                        instrument_id, side, opened_at_ns
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(deployment_instance_id, position_id, client_order_id)
                    DO NOTHING
                    """,
                    (instance, position, order, instrument, normalized_side, recorded_at_ns),
                )
            self._adjust_exposure_checkpoint(
                connection,
                str(row["policy_id"]),
                opening_notional,
                recorded_at_ns,
                source_digest=self._reservation_event_fingerprint(payload),
            )
            snapshot = self._reservation_snapshot(
                row,
                reserved=remaining,
                filled=filled,
                filled_quantity=filled_quantity,
                state=state,
            )
            self._record_reservation_event(
                connection,
                event_id,
                payload,
                str(policy_row["policy_id"]),
                snapshot,
                recorded_at_ns,
            )
            if breach is not None:
                # An order over its own cap can take the total over as well; each lifts alone.
                over = {_ORDER_FILL_LATCH} if breach == "per_order" else set()
                if settled_total > exposure.max_total_notional:
                    over.add(_TOTAL_FILL_LATCH)
                for reason_code in sorted(over):
                    self._latch_runner_risk(
                        connection,
                        policy_row,
                        reason_code=reason_code,
                        source_event_id=event_id,
                        recorded_at_ns=recorded_at_ns,
                    )
                reason = (
                    "per-order fill cap exceeded"
                    if breach == "per_order"
                    else "aggregate fill cap exceeded"
                )
                raise RunnerPostTradeRiskBreach(reason)
            return snapshot

    def record_position_reduction_fifo_sync(
        self,
        *,
        event_id: str,
        deployment_instance_id: UUID,
        position_id: str,
        reduction_notional: Decimal,
        reduction_quantity: Decimal,
        remembered_close: RememberedClose | None = None,
    ) -> OrderReservationSnapshot | None:
        instance = _uuid(deployment_instance_id, "deployment_instance_id")
        position = _non_empty(position_id, "position_id")
        reduction = Decimal(_decimal(reduction_notional, "reduction_notional", positive=True))
        quantity = Decimal(_decimal(reduction_quantity, "reduction_quantity", positive=True))
        payload = {
            "event_kind": "position_reduction_fifo",
            "deployment_instance_id": instance,
            "position_id": position,
            "reduction_notional": _decimal(reduction, "reduction_notional"),
            "reduction_quantity": _decimal(quantity, "reduction_quantity"),
        }
        with self._outbox.scoped_connection(instance=instance, write=True) as connection:
            if remembered_close is not None:
                # An account stream also reports other deployments' fills. Check
                # ownership in the same transaction that consumes the opening lots.
                placed = connection.execute(
                    "SELECT direction, order_role FROM runner_order_identity "
                    "WHERE deployment_instance_id = ? AND client_order_id = ?",
                    (instance, remembered_close.client_order_id),
                ).fetchone()
                if placed is None:
                    return None
                side = _non_empty(remembered_close.side, "side").lower().split(".")[-1]
                if (
                    side not in ("buy", "sell")
                    or placed["direction"] != side
                    or placed["order_role"] not in ("position_reduction", "protective_stop")
                ):
                    raise RunnerStateAuthorityError("reduction differs from the recorded exit")
            replay = self._reservation_event_replay(connection, event_id, payload)
            if replay is not None:
                return self._reservation_from_document(replay)
            rows = connection.execute(
                """
                SELECT reservation.*, lot.instrument_id, lot.side
                FROM runner_position_exposure_lot AS lot
                JOIN order_reservation AS reservation
                  ON reservation.deployment_instance_id = lot.deployment_instance_id
                 AND reservation.client_order_id = lot.client_order_id
                WHERE lot.deployment_instance_id = ? AND lot.position_id = ?
                  AND CAST(reservation.filled_quantity AS NUMERIC) > 0
                ORDER BY lot.opened_at_ns, lot.client_order_id
                """,
                (instance, position),
            ).fetchall()
            if remembered_close is not None and any(
                row["instrument_id"] != remembered_close.instrument_id
                or row["side"] == placed["direction"]
                for row in rows
            ):
                raise RunnerStateAuthorityError("recorded exit does not reduce these position lots")
            available = sum(
                (Decimal(str(row["filled_quantity"])) for row in rows),
                Decimal("0"),
            )
            if quantity > available:
                raise RunnerStateAuthorityError(
                    "position reduction exceeds durable position lot quantity"
                )
            reductions = allocate_fifo_cost(
                tuple(
                    PositionCostLot(
                        str(row["client_order_id"]),
                        Decimal(str(row["filled_quantity"])),
                        Decimal(str(row["filled_exposure"])),
                    )
                    for row in rows
                ),
                quantity,
            )
            rows_by_id = {str(row["client_order_id"]): row for row in rows}
            recorded_at_ns = time.time_ns()
            last_snapshot: OrderReservationSnapshot | None = None
            for reduction in reductions:
                row = rows_by_id[reduction.lot_id]
                self._reservation_policy(
                    connection,
                    str(row["policy_id"]),
                    deployment_instance_id=instance,
                    require_current=False,
                )
                filled_quantity = Decimal(str(row["filled_quantity"]))
                allocated = reduction.quantity
                filled = Decimal(str(row["filled_exposure"]))
                released = reduction.cost
                remaining_quantity = filled_quantity - allocated
                remaining_filled = filled - released
                reserved = Decimal(str(row["reserved_notional"]))
                state = (
                    "partially_filled"
                    if reserved > 0
                    else ("filled" if remaining_filled > 0 else "closed")
                )
                connection.execute(
                    """
                    UPDATE order_reservation
                    SET filled_exposure = ?, filled_quantity = ?, state = ?, updated_at_ns = ?
                    WHERE deployment_instance_id = ? AND client_order_id = ?
                    """,
                    (
                        _decimal(remaining_filled, "filled_exposure"),
                        _decimal(remaining_quantity, "filled_quantity"),
                        state,
                        recorded_at_ns,
                        instance,
                        row["client_order_id"],
                    ),
                )
                self._adjust_exposure_checkpoint(
                    connection,
                    str(row["policy_id"]),
                    -released,
                    recorded_at_ns,
                    source_digest=self._reservation_event_fingerprint(payload),
                )
                last_snapshot = self._reservation_snapshot(
                    row,
                    reserved=reserved,
                    filled=remaining_filled,
                    filled_quantity=remaining_quantity,
                    state=state,
                )
            if last_snapshot is None:
                raise RunnerStateAuthorityError("position reduction has no durable position lots")
            self._record_reservation_event(
                connection,
                event_id,
                payload,
                str(last_snapshot.policy_id),
                last_snapshot,
                recorded_at_ns,
            )
            return last_snapshot

    async def record_position_reduction(
        self,
        *,
        event_id: str,
        deployment_instance_id: UUID,
        client_order_id: str,
        reduction_notional: Decimal,
        reduction_quantity: Decimal,
    ) -> OrderReservationSnapshot:
        return await asyncio.to_thread(
            self._record_position_reduction,
            event_id,
            deployment_instance_id,
            client_order_id,
            reduction_notional,
            reduction_quantity,
        )

    def record_position_reduction_sync(
        self,
        *,
        event_id: str,
        deployment_instance_id: UUID,
        client_order_id: str,
        reduction_notional: Decimal,
        reduction_quantity: Decimal,
    ) -> OrderReservationSnapshot:
        return self._record_position_reduction(
            event_id,
            deployment_instance_id,
            client_order_id,
            reduction_notional,
            reduction_quantity,
        )

    def _record_position_reduction(
        self,
        event_id: str,
        deployment_instance_id: UUID,
        client_order_id: str,
        reduction_notional: Decimal,
        reduction_quantity: Decimal,
    ) -> OrderReservationSnapshot:
        instance = _uuid(deployment_instance_id, "deployment_instance_id")
        order = _non_empty(client_order_id, "client_order_id")
        reduction = Decimal(_decimal(reduction_notional, "reduction_notional", positive=True))
        quantity = Decimal(_decimal(reduction_quantity, "reduction_quantity", positive=True))
        payload = {
            "event_kind": "position_reduction",
            "deployment_instance_id": instance,
            "client_order_id": order,
            "reduction_notional": _decimal(reduction, "reduction_notional"),
            "reduction_quantity": _decimal(quantity, "reduction_quantity"),
        }
        with self._outbox.scoped_connection(instance=instance, write=True) as connection:
            replay = self._reservation_event_replay(connection, event_id, payload)
            if replay is not None:
                return self._reservation_from_document(replay)
            row = self._reservation_row(connection, instance, order)
            self._reservation_policy(
                connection,
                str(row["policy_id"]),
                deployment_instance_id=instance,
                require_current=False,
            )
            filled = Decimal(str(row["filled_exposure"]))
            filled_quantity = Decimal(str(row["filled_quantity"]))
            if filled_quantity <= 0:
                raise RunnerStateAuthorityError("position reduction has no durable filled quantity")
            if quantity > filled_quantity:
                raise RunnerStateAuthorityError(
                    "position reduction exceeds durable filled quantity"
                )
            remaining_quantity = filled_quantity - quantity
            released_exposure = released_position_cost(filled, filled_quantity, quantity)
            remaining_filled = filled - released_exposure
            reserved = Decimal(str(row["reserved_notional"]))
            state = (
                "partially_filled"
                if reserved > 0
                else ("filled" if remaining_filled > 0 else "closed")
            )
            recorded_at_ns = time.time_ns()
            connection.execute(
                """
                UPDATE order_reservation
                SET filled_exposure = ?, filled_quantity = ?, state = ?, updated_at_ns = ?
                WHERE deployment_instance_id = ? AND client_order_id = ?
                """,
                (
                    _decimal(remaining_filled, "filled_exposure"),
                    _decimal(remaining_quantity, "filled_quantity"),
                    state,
                    recorded_at_ns,
                    instance,
                    order,
                ),
            )
            self._adjust_exposure_checkpoint(
                connection,
                str(row["policy_id"]),
                -released_exposure,
                recorded_at_ns,
                source_digest=self._reservation_event_fingerprint(payload),
            )
            snapshot = self._reservation_snapshot(
                row,
                reserved=reserved,
                filled=remaining_filled,
                filled_quantity=remaining_quantity,
                state=state,
            )
            self._record_reservation_event(
                connection,
                event_id,
                payload,
                str(row["policy_id"]),
                snapshot,
                recorded_at_ns,
            )
            return snapshot

    async def rebuild_runner_exposure(
        self,
        *,
        event_id: str,
        policy_id: UUID,
        open_exposure: Decimal,
        active_reservations: Sequence[OrderReservationRebuildEntry],
        source_digest: str,
    ) -> RunnerExposureSnapshot:
        return await asyncio.to_thread(
            self._rebuild_runner_exposure,
            event_id,
            policy_id,
            open_exposure,
            active_reservations,
            source_digest,
        )

    def _rebuild_runner_exposure(
        self,
        event_id: str,
        policy_id: UUID,
        open_exposure: Decimal,
        active_reservations: Sequence[OrderReservationRebuildEntry],
        source_digest: str,
    ) -> RunnerExposureSnapshot:
        policy = _uuid(policy_id, "policy_id")
        opened = Decimal(_decimal(open_exposure, "open_exposure"))
        if not _LOWER_HEX_64.fullmatch(source_digest):
            raise RunnerStateAuthorityError("exposure source digest is invalid")
        entries: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for entry in active_reservations:
            instance = _uuid(entry.deployment_instance_id, "deployment_instance_id")
            order = _non_empty(entry.client_order_id, "client_order_id")
            reserved = Decimal(
                _decimal(entry.reserved_notional, "reserved_notional", positive=True)
            )
            key = (instance, order)
            if key in seen:
                raise RunnerStateAuthorityError("duplicate rebuild reservation")
            seen.add(key)
            entries.append(
                {
                    "deployment_instance_id": instance,
                    "client_order_id": order,
                    "reserved_notional": _decimal(reserved, "reserved_notional"),
                }
            )
        entries.sort(
            key=lambda value: (
                value["deployment_instance_id"],
                value["client_order_id"],
            )
        )
        payload = {
            "event_kind": "rebuild",
            "policy_id": policy,
            "open_exposure": _decimal(opened, "open_exposure"),
            "active_reservations": entries,
            "source_digest": source_digest,
        }
        with self._outbox._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            replay = self._reservation_event_replay(connection, event_id, payload)
            if replay is not None:
                return self._exposure_from_document(replay)
            policy_row = self._reservation_policy(connection, policy)
            max_order = Decimal(str(policy_row["max_order_notional"]))
            for entry in entries:
                self._reservation_policy(
                    connection,
                    policy,
                    deployment_instance_id=entry["deployment_instance_id"],
                )
                if Decimal(entry["reserved_notional"]) > max_order:
                    raise RunnerStateAuthorityError("rebuild reservation exceeds per-order cap")
            recorded_at_ns = time.time_ns()
            connection.execute(
                """
                UPDATE order_reservation
                SET reserved_notional = '0', filled_exposure = '0', filled_quantity = '0',
                    state = 'released', updated_at_ns = ?
                WHERE policy_id IN (
                    SELECT policy_id FROM runner_cap_policy
                    WHERE tenant_scope = ? AND trading_mode = ? AND runner_id = ?
                )
                """,
                (
                    recorded_at_ns,
                    policy_row["tenant_scope"],
                    policy_row["trading_mode"],
                    policy_row["runner_id"],
                ),
            )
            for entry in entries:
                connection.execute(
                    """
                    INSERT INTO order_reservation (
                        deployment_instance_id, client_order_id, policy_id,
                        reserved_notional, filled_exposure, filled_quantity,
                        state, updated_at_ns
                    ) VALUES (?, ?, ?, ?, '0', '0', 'reserved', ?)
                    ON CONFLICT(deployment_instance_id, client_order_id) DO UPDATE SET
                        policy_id = excluded.policy_id,
                        reserved_notional = excluded.reserved_notional,
                        filled_exposure = '0',
                        filled_quantity = '0',
                        state = 'reserved',
                        updated_at_ns = excluded.updated_at_ns
                    """,
                    (
                        entry["deployment_instance_id"],
                        entry["client_order_id"],
                        policy,
                        entry["reserved_notional"],
                        recorded_at_ns,
                    ),
                )
            connection.execute(
                """
                DELETE FROM runner_exposure_checkpoint
                WHERE policy_id IN (
                    SELECT policy_id FROM runner_cap_policy
                    WHERE tenant_scope = ? AND trading_mode = ? AND runner_id = ?
                )
                """,
                (
                    policy_row["tenant_scope"],
                    policy_row["trading_mode"],
                    policy_row["runner_id"],
                ),
            )
            connection.execute(
                """
                INSERT INTO runner_exposure_checkpoint (
                    policy_id, open_exposure, reconstructed_at_ns, source_digest
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(policy_id) DO UPDATE SET
                    open_exposure = excluded.open_exposure,
                    reconstructed_at_ns = excluded.reconstructed_at_ns,
                    source_digest = excluded.source_digest
                """,
                (
                    policy,
                    _decimal(opened, "open_exposure"),
                    recorded_at_ns,
                    source_digest,
                ),
            )
            connection.execute(
                """
                UPDATE runner_risk_latch
                SET cleared_at_ns = ?
                WHERE tenant_scope = ? AND trading_mode = ? AND runner_id = ?
                  AND cleared_at_ns IS NULL
                """,
                (
                    recorded_at_ns,
                    policy_row["tenant_scope"],
                    policy_row["trading_mode"],
                    policy_row["runner_id"],
                ),
            )
            exposure = self._runner_exposure(connection, policy_row)
            self._record_reservation_event(
                connection,
                event_id,
                payload,
                policy,
                exposure,
                recorded_at_ns,
            )
            return exposure

    async def settle_fill_cap_latch(self, trading_mode: str) -> RunnerFillCapLatch | None:
        """Lift what the books no longer bear out, and say what fills over a cap latched.

        None where no fill of this mode ever went over a cap. Without this a latch lifts
        only when the next order that adds exposure asks.
        """
        return await asyncio.to_thread(self.settle_fill_cap_latch_sync, trading_mode)

    def settle_fill_cap_latch_sync(self, trading_mode: str) -> RunnerFillCapLatch | None:
        scope = {
            "tenant_scope": self._tenant_id,
            "trading_mode": trading_mode,
            "runner_id": str(self._runner_id),
        }
        fill_reasons = {_ORDER_FILL_LATCH, _TOTAL_FILL_LATCH}
        with self._outbox.scoped_connection() as connection:
            standing = bool(self._latched_reasons(connection, scope) & fill_reasons)
        with self._outbox.scoped_connection(write=standing) as connection:
            if standing:
                policy_row = self._current_policy_for_scope(
                    connection, scope, require_admission=False
                )
                self._settle_fill_latch(connection, policy_row, time.time_ns())
            row = self._risk_latch(connection, scope)
            named = {} if row is None else str(row["reason_code"]).split(_LATCH_REASON_SEPARATOR)
            reasons = fill_reasons.intersection(named)
            if not reasons:
                return None
            policy_row = self._current_policy_for_scope(connection, scope, require_admission=False)
            total = self._runner_exposure(connection, policy_row)
            return RunnerFillCapLatch(
                latched_at_ns=int(row["latched_at_ns"]),
                cleared_at_ns=None if row["cleared_at_ns"] is None else int(row["cleared_at_ns"]),
                order=(
                    FillCapReading(
                        self._largest_open_order(connection, policy_row),
                        Decimal(str(policy_row["max_order_notional"])),
                    )
                    if _ORDER_FILL_LATCH in reasons
                    else None
                ),
                total=(
                    FillCapReading(total.total_exposure, total.max_total_notional)
                    if _TOTAL_FILL_LATCH in reasons
                    else None
                ),
            )

    async def load_order_reservation(
        self,
        deployment_instance_id: UUID,
        client_order_id: str,
    ) -> OrderReservationSnapshot:
        return await asyncio.to_thread(
            self._load_order_reservation,
            deployment_instance_id,
            client_order_id,
        )

    def load_order_reservation_sync(
        self,
        deployment_instance_id: UUID,
        client_order_id: str,
    ) -> OrderReservationSnapshot:
        return self._load_order_reservation(deployment_instance_id, client_order_id)

    def unsettled_order_reservations_sync(
        self, deployment_instance_id: UUID
    ) -> tuple[OrderReservationSnapshot, ...]:
        """Read the original instance's reservations that still carry reserved exposure."""
        instance = _uuid(deployment_instance_id, "deployment_instance_id")
        with self._outbox.scoped_connection(instance=instance) as connection:
            rows = connection.execute(
                """
                SELECT * FROM order_reservation
                WHERE deployment_instance_id = ? AND reserved_notional <> '0'
                ORDER BY client_order_id
                """,
                (instance,),
            ).fetchall()
        return tuple(
            self._reservation_snapshot(row)
            for row in rows
            if Decimal(row["reserved_notional"]) != 0
        )

    def _papertrade_dispatch_writer(self, lease: PlatformProcessLease) -> sqlite3.Connection:
        authority = lease.authority
        control = self._outbox._opening_control
        if (
            control.connection is None
            or not control.connection.in_transaction
            or authority.trading_mode != "live"
            or control.scope
            != (
                self._tenant_id,
                str(self._runner_id),
                str(authority.deployment_instance_id),
                str(authority.deployment_spec_id),
                authority.deployment_spec_digest,
                authority.generation,
                authority.trading_mode,
            )
        ):
            raise RunnerStateAuthorityError("Papertrade dispatch requires its signed scope writer")
        return control.connection

    def record_papertrade_opening_queued_sync(
        self, lease: PlatformProcessLease, client_order_id: str
    ) -> None:
        """Commit dispatch provenance alongside the opening's notional reservation."""
        connection = self._papertrade_dispatch_writer(lease)
        instance = str(lease.authority.deployment_instance_id)
        journal = lease.registered_papertrade_journal
        reservation = self._reservation_snapshot(
            self._reservation_row(connection, instance, client_order_id)
        )
        if (
            journal.journal_id is None
            or reservation.state != "reserved"
            or reservation.reserved_notional <= 0
            or reservation.filled_quantity
            or reservation.filled_exposure
        ):
            raise RunnerStateAuthorityError(
                "Papertrade queued dispatch differs from its reservation"
            )
        connection.execute(
            """
            INSERT INTO runner_papertrade_opening_dispatch
                (instance_id,client_order_id,owner_id,journal_id,minimum_revision,policy_id,reserved_notional,phase)
            VALUES (?,?,?,?,?,?,?,'queued')
            """,
            (
                instance,
                client_order_id,
                str(lease.owner_id),
                str(journal.journal_id),
                journal.minimum_revision,
                str(reservation.policy_id),
                _decimal(reservation.reserved_notional, "reserved_notional"),
            ),
        )

    def record_papertrade_opening_attempt_sync(
        self,
        lease: PlatformProcessLease,
        client_order_id: str,
        *,
        native: tuple[NativeDispatchBinding, RuntimeStoreIdentity] | None = None,
    ) -> bool:
        """Move a queued opening out of the provably unsent state."""
        connection = self._papertrade_dispatch_writer(lease)
        instance = str(lease.authority.deployment_instance_id)
        journal = lease.registered_papertrade_journal
        row = connection.execute(
            """
            SELECT phase,policy_id,reserved_notional FROM runner_papertrade_opening_dispatch
            WHERE instance_id=? AND client_order_id=? AND owner_id=? AND journal_id=?
            """,
            (instance, client_order_id, str(lease.owner_id), str(journal.journal_id)),
        ).fetchone()
        if row is None:
            raise RunnerStateAuthorityError("Papertrade dispatch has no committed queue record")
        if row["phase"] != "queued":
            return False
        if native is not None:
            binding, observed = native
            reservation = self._reservation_snapshot(
                self._reservation_row(connection, instance, client_order_id)
            )
            if (
                binding.reduce_only
                or binding.client_order_id != client_order_id
                or reservation.state != "reserved"
                or reservation.filled_quantity
                or reservation.filled_exposure
                or str(reservation.policy_id) != row["policy_id"]
                or binding.quantity != reservation.reserved_notional
                or reservation.reserved_notional != Decimal(row["reserved_notional"])
            ):
                raise RunnerStateAuthorityError(
                    "Native send arm differs from its opening reservation"
                )
            self._arm_papertrade_native_send(connection, lease, binding, observed)
        connection.execute(
            """
            UPDATE runner_papertrade_opening_dispatch SET phase='attempted'
            WHERE instance_id=? AND client_order_id=?
            """,
            (instance, client_order_id),
        )
        return True

    @staticmethod
    def _arm_papertrade_native_send(
        connection: sqlite3.Connection,
        lease: PlatformProcessLease,
        binding: NativeDispatchBinding,
        missing_journal: RuntimeStoreIdentity,
    ) -> None:
        lease.require_papertrade_journal(missing_journal)
        if binding.native_account_id != "PAPERTRADE-001" or binding.client_id != "PAPERTRADE":
            raise RunnerStateAuthorityError("Native send arm names another Papertrade route")
        connection.execute(
            """
            INSERT INTO runner_papertrade_native_send
                (instance_id,client_order_id,owner_id,journal_id,minimum_revision,binding_json)
            VALUES(?,?,?,?,?,?)
            """,
            (
                str(lease.authority.deployment_instance_id),
                binding.client_order_id,
                str(lease.owner_id),
                str(missing_journal.store_id),
                missing_journal.sequence,
                binding.document().encode(),
            ),
        )

    def arm_papertrade_native_close_sync(
        self,
        lease: PlatformProcessLease,
        binding: NativeDispatchBinding,
        missing_journal: RuntimeStoreIdentity,
    ) -> None:
        """Bind the exact approved reduction before handing it to Native."""
        connection = self._papertrade_dispatch_writer(lease)
        if not binding.reduce_only:
            raise RunnerStateAuthorityError("Native close arm requires an approved reduction")
        self._arm_papertrade_native_send(connection, lease, binding, missing_journal)

    def acknowledge_papertrade_native_send_sync(
        self, lease: PlatformProcessLease, evidence: NativeDispatchAcknowledgement
    ) -> None:
        """Persist one host receipt for the exact Native journal order."""
        from custos.core.local_runtime_state import RuntimeStoreIdentity

        connection = self._papertrade_dispatch_writer(lease)
        lease.require_papertrade_journal(
            RuntimeStoreIdentity(evidence.journal_id, evidence.journal_revision)
        )
        instance = str(lease.authority.deployment_instance_id)
        identifier = evidence.binding.client_order_id
        row = connection.execute(
            """
            SELECT minimum_revision,binding_json,receipt_json
            FROM runner_papertrade_native_send
            WHERE instance_id=? AND client_order_id=? AND owner_id=? AND journal_id=?
            """,
            (instance, identifier, str(lease.owner_id), str(evidence.journal_id)),
        ).fetchone()
        if (
            row is None
            or row["binding_json"] != evidence.binding.document().encode()
            or evidence.journal_revision <= row["minimum_revision"]
        ):
            raise RunnerStateAuthorityError("Native acknowledgement differs from its armed order")
        if not evidence.binding.reduce_only:
            dispatch = connection.execute(
                """
                SELECT policy_id,reserved_notional FROM runner_papertrade_opening_dispatch
                WHERE instance_id=? AND client_order_id=? AND owner_id=? AND journal_id=? AND phase='attempted'
                """,
                (instance, identifier, str(lease.owner_id), str(evidence.journal_id)),
            ).fetchone()
            reservation = self._reservation_snapshot(
                self._reservation_row(connection, instance, identifier)
            )
            if (
                dispatch is None
                or reservation.state != "reserved"
                or reservation.filled_quantity
                or reservation.filled_exposure
                or str(reservation.policy_id) != dispatch["policy_id"]
                or reservation.reserved_notional != Decimal(dispatch["reserved_notional"])
                or reservation.reserved_notional != evidence.binding.quantity
            ):
                raise RunnerStateAuthorityError(
                    "Native acknowledgement has no original opening reservation"
                )
        receipt = {
            "intent_id": evidence.intent_id,
            "command_keccak256": evidence.command_keccak256,
            "deadline": evidence.deadline,
        }
        if row["receipt_json"] is not None:
            previous = json.loads(row["receipt_json"])
            revision = previous.pop("journal_revision")
            if (
                previous != receipt
                or type(revision) is not int
                or not row["minimum_revision"] < revision <= evidence.journal_revision
            ):
                raise RunnerStateAuthorityError(
                    "Native acknowledgement conflicts with its first receipt"
                )
            return
        connection.execute(
            "UPDATE runner_papertrade_native_send SET receipt_json=? WHERE instance_id=? AND client_order_id=?",
            (
                _canonical_json_bytes({**receipt, "journal_revision": evidence.journal_revision}),
                instance,
                identifier,
            ),
        )

    def release_unsent_papertrade_opening_sync(
        self,
        lease: PlatformProcessLease,
        client_order_id: str,
        missing_journal: RuntimeStoreIdentity,
    ) -> bool:
        """Release a queued or armed but unacknowledged predecessor with no Native order."""
        connection = self._papertrade_dispatch_writer(lease)
        lease.require_papertrade_journal(missing_journal)
        instance = str(lease.authority.deployment_instance_id)
        row = connection.execute(
            """
            SELECT dispatch.minimum_revision,dispatch.policy_id,dispatch.reserved_notional,
                   dispatch.phase,send.minimum_revision AS send_revision,
                   send.binding_json AS send_binding,send.receipt_json AS send_receipt
            FROM runner_papertrade_opening_dispatch AS dispatch
            JOIN platform_process_bindings AS previous ON previous.owner_id=dispatch.owner_id
            JOIN platform_process_bindings AS current ON current.owner_id=?
            LEFT JOIN runner_papertrade_native_send AS send ON send.instance_id=dispatch.instance_id
              AND send.client_order_id=dispatch.client_order_id AND send.owner_id=dispatch.owner_id
              AND send.journal_id=dispatch.journal_id
            WHERE dispatch.instance_id=? AND dispatch.client_order_id=? AND dispatch.journal_id=?
              AND previous.process_epoch<current.process_epoch
              AND previous.instance_id=current.instance_id AND current.instance_id=dispatch.instance_id
              AND previous.registry_id=current.registry_id AND previous.context=current.context
              AND previous.aliases=current.aliases AND previous.adapter_binding=current.adapter_binding
            """,
            (str(lease.owner_id), instance, client_order_id, str(missing_journal.store_id)),
        ).fetchone()
        if row is None or missing_journal.sequence < row["minimum_revision"]:
            return False
        if row["phase"] == "attempted":
            if (
                row["send_binding"] is None
                or row["send_receipt"] is not None
                or missing_journal.sequence < row["send_revision"]
            ):
                return False
            binding = NativeDispatchBinding.from_document(row["send_binding"].decode())
            if (
                binding.reduce_only
                or binding.client_order_id != client_order_id
                or binding.quantity != Decimal(row["reserved_notional"])
            ):
                return False
        reservation = self._reservation_snapshot(
            self._reservation_row(connection, instance, client_order_id)
        )
        if (
            reservation.state != "reserved"
            or reservation.filled_quantity
            or reservation.filled_exposure
            or str(reservation.policy_id) != row["policy_id"]
            or reservation.reserved_notional != Decimal(row["reserved_notional"])
        ):
            return False
        self.release_order_reservation_sync(
            event_id=f"papertrade-stop-not-dispatched:{instance}:{client_order_id}",
            deployment_instance_id=lease.authority.deployment_instance_id,
            client_order_id=client_order_id,
            reason="canceled",
        )
        return True

    def papertrade_stop_position_is_booked_sync(
        self,
        deployment_instance_id: UUID,
        *,
        position_id: str,
        instrument_id: str,
        side: str,
        quantity: Decimal,
    ) -> bool:
        """Check a single live venue position against its durable opening lots."""
        instance = _uuid(deployment_instance_id, "deployment_instance_id")
        with self._outbox.scoped_connection(instance=instance) as connection:
            rows = connection.execute(
                """
                SELECT lot.instrument_id, lot.side, reservation.filled_quantity
                FROM runner_position_exposure_lot AS lot
                JOIN order_reservation AS reservation USING(deployment_instance_id, client_order_id)
                WHERE lot.deployment_instance_id = ? AND lot.position_id = ?
                """,
                (instance, position_id),
            ).fetchall()
        booked = Decimal(0)
        for row in rows:
            part = Decimal(row["filled_quantity"])
            if part == 0:
                continue
            if (
                not part.is_finite()
                or part < 0
                or (row["instrument_id"], row["side"]) != (instrument_id, side)
            ):
                return False
            booked += part
        return quantity > 0 and booked == quantity

    def _recovered_opening_fact_scope(self, instance: str) -> bytes:
        control = self._outbox._opening_control
        if control.connection is None or control.scope is None or control.scope[2] != instance:
            raise RunnerStateAuthorityError(
                "recovered opening facts require their held STOP writer"
            )
        return _canonical_json_bytes(control.scope)

    def remember_recovered_opening_facts_sync(
        self, deployment_instance_id: UUID, facts: Sequence[Mapping[str, Any]]
    ) -> None:
        """Preserve the exact opening facts while risk reduction remains available."""
        instance = _uuid(deployment_instance_id, "deployment_instance_id")
        scope = self._recovered_opening_fact_scope(instance)
        if tuple(fact["kind"] for fact in facts) != ("execution_fill", "fill", "fee"):
            raise RunnerFactContractError("recovered opening facts are incomplete")
        for fact in facts:
            validate_runner_fact_payload(fact)
        event_id = _uuid(facts[0]["event_id"], "execution fill event")
        payload = _canonical_json_bytes(facts)
        with self._outbox.scoped_connection(instance=instance, write=True) as connection:
            existing = connection.execute(
                "SELECT scope,facts FROM runner_recovered_opening_facts WHERE event_id=?",
                (event_id,),
            ).fetchone()
            if existing is None:
                connection.execute(
                    "INSERT INTO runner_recovered_opening_facts VALUES(?,?,?,?)",
                    (event_id, instance, scope, payload),
                )
            elif tuple(existing) != (scope, payload):
                raise RunnerStateDurabilityError("recovered opening fact payload changed")

    def pending_recovered_opening_facts_sync(
        self, deployment_instance_id: UUID
    ) -> tuple[tuple[dict[str, Any], ...], ...]:
        instance = _uuid(deployment_instance_id, "deployment_instance_id")
        scope = self._recovered_opening_fact_scope(instance)
        with self._outbox.scoped_connection(instance=instance) as connection:
            rows = connection.execute(
                """
                SELECT event_id,scope,facts FROM runner_recovered_opening_facts
                WHERE instance_id=? ORDER BY event_id
                """,
                (instance,),
            ).fetchall()
        groups = []
        for row in rows:
            facts = json.loads(row["facts"])
            if (
                row["scope"] != scope
                or _canonical_json_bytes(facts) != row["facts"]
                or tuple(fact["kind"] for fact in facts) != ("execution_fill", "fill", "fee")
                or facts[0]["event_id"] != row["event_id"]
            ):
                raise RunnerStateDurabilityError("recovered opening fact scope changed")
            groups.append(tuple(facts))
        return tuple(groups)

    def complete_recovered_opening_facts_sync(
        self, authority: RunnerFactAuthority, facts: Sequence[Mapping[str, Any]]
    ) -> None:
        self._outbox._require_control_fact_scope(authority)
        instance = str(authority.deployment_instance_id)
        scope = self._recovered_opening_fact_scope(instance)
        event_ids = tuple(_uuid(fact["event_id"], "recovered event") for fact in facts)
        with self._outbox.scoped_connection(instance=instance, write=True) as connection:
            seen = connection.execute(
                "SELECT count(*) FROM runner_fact_seen_event WHERE stream_key=? AND event_id IN (?,?,?)",
                (authority.stream_key, *event_ids),
            ).fetchone()[0]
            if seen != 3:
                raise RunnerStateDurabilityError("recovered opening facts have not been enqueued")
            deleted = connection.execute(
                "DELETE FROM runner_recovered_opening_facts WHERE event_id=? AND scope=? AND facts=?",
                (event_ids[0], scope, _canonical_json_bytes(facts)),
            )
            if deleted.rowcount != 1:
                raise RunnerStateDurabilityError("recovered opening obligation changed")

    def has_order_reservation_sync(
        self,
        deployment_instance_id: UUID,
        client_order_id: str,
    ) -> bool:
        """Return whether a terminal engine event has durable exposure to release."""

        instance = _uuid(deployment_instance_id, "deployment_instance_id")
        order = _non_empty(client_order_id, "client_order_id")
        with self._outbox.scoped_connection(instance=instance, write=False) as connection:
            return (
                connection.execute(
                    """
                    SELECT 1 FROM order_reservation
                    WHERE deployment_instance_id = ? AND client_order_id = ?
                    """,
                    (instance, order),
                ).fetchone()
                is not None
            )

    def _load_order_reservation(
        self,
        deployment_instance_id: UUID,
        client_order_id: str,
    ) -> OrderReservationSnapshot:
        with self._outbox.scoped_connection(
            instance=deployment_instance_id, write=False
        ) as connection:
            row = self._reservation_row(
                connection,
                _uuid(deployment_instance_id, "deployment_instance_id"),
                _non_empty(client_order_id, "client_order_id"),
            )
            return self._reservation_snapshot(row)

    async def load_runner_exposure(
        self,
        policy_id: UUID,
    ) -> RunnerExposureSnapshot:
        return await asyncio.to_thread(self._load_runner_exposure, policy_id)

    def _load_runner_exposure(self, policy_id: UUID) -> RunnerExposureSnapshot:
        with self._outbox.scoped_connection(write=False) as connection:
            policy_row = self._reservation_policy(connection, _uuid(policy_id, "policy_id"))
            return self._runner_exposure(connection, policy_row)

    def _reservation_policy(
        self,
        connection: sqlite3.Connection,
        policy_id: str,
        *,
        deployment_instance_id: str | None = None,
        require_current: bool = True,
    ) -> sqlite3.Row:
        row = connection.execute(
            """
            SELECT policy.* FROM runner_cap_policy AS policy
            WHERE policy.policy_id = ?
            """,
            (policy_id,),
        ).fetchone()
        now_ns = time.time_ns()
        if (
            row is None
            or row["tenant_scope"] != self._tenant_id
            or row["runner_id"] != str(self._runner_id)
            or row["policy_status"] not in {"active", "revoked", "expired"}
            or (require_current and row["policy_status"] != "active")
        ):
            raise RunnerStateAuthorityError("reservation policy is outside runner authority")
        if require_current:
            head = self._current_policy_for_scope(connection, row)
            if (
                head["policy_id"] != row["policy_id"]
                or now_ns < int(row["effective_at_ns"])
                or now_ns >= int(row["expires_at_ns"])
            ):
                raise RunnerStateAuthorityError(
                    "reservation requires the current effective runner policy"
                )
        if deployment_instance_id is not None:
            desired = connection.execute(
                """
                SELECT tenant_id, trading_mode, runner_id
                FROM desired_deployments WHERE deployment_instance_id = ?
                """,
                (deployment_instance_id,),
            ).fetchone()
            if (
                desired is None
                or desired["tenant_id"] != self._tenant_id
                or desired["runner_id"] != str(self._runner_id)
                or desired["trading_mode"] != row["trading_mode"]
            ):
                raise RunnerStateAuthorityError(
                    "reservation instance is outside runner policy scope"
                )
        return row

    @staticmethod
    def _current_policy_for_scope(
        connection: sqlite3.Connection,
        policy_row: Mapping[str, Any],
        *,
        require_admission: bool = True,
    ) -> sqlite3.Row:
        row = connection.execute(
            """
            SELECT policy.* FROM runner_cap_policy_head AS head
            JOIN runner_cap_policy AS policy ON policy.policy_id = head.policy_id
            WHERE head.tenant_scope = ? AND head.trading_mode = ? AND head.runner_id = ?
            """,
            (
                policy_row["tenant_scope"],
                policy_row["trading_mode"],
                policy_row["runner_id"],
            ),
        ).fetchone()
        now_ns = time.time_ns()
        if (
            row is None
            or row["policy_status"] not in {"active", "revoked", "expired"}
            or (
                require_admission
                and (
                    row["policy_status"] != "active"
                    or now_ns < int(row["effective_at_ns"])
                    or now_ns >= int(row["expires_at_ns"])
                )
            )
        ):
            raise RunnerStateAuthorityError(
                "reservation requires the current effective runner policy"
            )
        return row

    def _require_runner_risk_unlatched(
        self,
        connection: sqlite3.Connection,
        policy_row: Mapping[str, Any],
    ) -> None:
        reasons = self._settle_fill_latch(connection, policy_row, time.time_ns())
        if reasons:
            raise RunnerStateAuthorityError(
                f"runner risk latch is active: {_LATCH_REASON_SEPARATOR.join(sorted(reasons))}"
            )

    def _settle_fill_latch(
        self,
        connection: sqlite3.Connection,
        policy_row: Mapping[str, Any],
        settled_at_ns: int,
    ) -> frozenset[str]:
        """Lift what a fill over a cap latched once the books are back within that cap.

        ``policy_row`` is the policy in force, whose caps decide. Returns what still stands.
        """
        reasons = self._latched_reasons(connection, policy_row)
        lifted = set()
        if (
            _TOTAL_FILL_LATCH in reasons
            and self._runner_exposure(connection, policy_row).within_policy
        ):
            lifted.add(_TOTAL_FILL_LATCH)
        if _ORDER_FILL_LATCH in reasons and self._largest_open_order(
            connection, policy_row
        ) <= Decimal(str(policy_row["max_order_notional"])):
            lifted.add(_ORDER_FILL_LATCH)
        if lifted:
            self._lift_runner_risk(connection, policy_row, lifted, settled_at_ns)
        return reasons - lifted

    @staticmethod
    def _largest_open_order(
        connection: sqlite3.Connection, policy_row: Mapping[str, Any]
    ) -> Decimal:
        """The most that is still open of what any one order opened, at its entry cost."""
        rows = connection.execute(
            """
            SELECT reservation.filled_exposure FROM order_reservation AS reservation
            JOIN runner_cap_policy AS policy ON policy.policy_id = reservation.policy_id
            WHERE policy.tenant_scope = ? AND policy.trading_mode = ? AND policy.runner_id = ?
              AND reservation.state IN ('partially_filled', 'filled')
            """,
            (policy_row["tenant_scope"], policy_row["trading_mode"], policy_row["runner_id"]),
        )
        return max((Decimal(str(row["filled_exposure"])) for row in rows), default=Decimal(0))

    @staticmethod
    def _risk_latch(connection: sqlite3.Connection, scope: Mapping[str, Any]) -> sqlite3.Row | None:
        return connection.execute(
            """
            SELECT * FROM runner_risk_latch
            WHERE tenant_scope = ? AND trading_mode = ? AND runner_id = ?
            """,
            (scope["tenant_scope"], scope["trading_mode"], scope["runner_id"]),
        ).fetchone()

    @classmethod
    def _latched_reasons(
        cls, connection: sqlite3.Connection, scope: Mapping[str, Any]
    ) -> frozenset[str]:
        row = cls._risk_latch(connection, scope)
        if row is None or row["cleared_at_ns"] is not None:
            return frozenset()
        return frozenset(str(row["reason_code"]).split(_LATCH_REASON_SEPARATOR))

    @classmethod
    def _lift_runner_risk(
        cls,
        connection: sqlite3.Connection,
        scope: Mapping[str, Any],
        lifted: Iterable[str],
        lifted_at_ns: int,
    ) -> None:
        """Take reasons out of the latch. The last one stays in the row, as what was lifted."""
        reasons = cls._latched_reasons(connection, scope)
        remaining = reasons.difference(lifted)
        if remaining == reasons:
            return
        connection.execute(
            """
            UPDATE runner_risk_latch SET reason_code = ?, cleared_at_ns = ?
            WHERE tenant_scope = ? AND trading_mode = ? AND runner_id = ?
            """,
            (
                _LATCH_REASON_SEPARATOR.join(sorted(remaining or reasons)),
                None if remaining else lifted_at_ns,
                scope["tenant_scope"],
                scope["trading_mode"],
                scope["runner_id"],
            ),
        )

    @classmethod
    def _latch_runner_risk(
        cls,
        connection: sqlite3.Connection,
        policy_row: Mapping[str, Any],
        *,
        reason_code: str,
        source_event_id: str,
        recorded_at_ns: int,
    ) -> None:
        """Add a reason. A latch that already stands keeps the time it was first taken."""
        reasons = cls._latched_reasons(connection, policy_row)
        connection.execute(
            """
            INSERT INTO runner_risk_latch (
                tenant_scope, trading_mode, runner_id, policy_id,
                reason_code, source_event_id, latched_at_ns, cleared_at_ns
            ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL)
            ON CONFLICT(tenant_scope, trading_mode, runner_id) DO UPDATE SET
                policy_id = excluded.policy_id,
                reason_code = excluded.reason_code,
                source_event_id = excluded.source_event_id,
                latched_at_ns = CASE
                    WHEN runner_risk_latch.cleared_at_ns IS NULL
                    THEN runner_risk_latch.latched_at_ns
                    ELSE excluded.latched_at_ns
                END,
                cleared_at_ns = NULL
            """,
            (
                policy_row["tenant_scope"],
                policy_row["trading_mode"],
                policy_row["runner_id"],
                policy_row["policy_id"],
                _LATCH_REASON_SEPARATOR.join(sorted(reasons | {reason_code})),
                _non_empty(source_event_id, "source_event_id"),
                recorded_at_ns,
            ),
        )

    @staticmethod
    def _reservation_row(
        connection: sqlite3.Connection,
        deployment_instance_id: str,
        client_order_id: str,
    ) -> sqlite3.Row:
        row = connection.execute(
            """
            SELECT * FROM order_reservation
            WHERE deployment_instance_id = ? AND client_order_id = ?
            """,
            (deployment_instance_id, client_order_id),
        ).fetchone()
        if row is None:
            raise RunnerStateAuthorityError("order reservation is missing")
        return row

    @staticmethod
    def _reservation_snapshot(
        row: Mapping[str, Any],
        *,
        reserved: Decimal | None = None,
        filled: Decimal | None = None,
        filled_quantity: Decimal | None = None,
        state: str | None = None,
    ) -> OrderReservationSnapshot:
        return OrderReservationSnapshot(
            deployment_instance_id=UUID(str(row["deployment_instance_id"])),
            client_order_id=str(row["client_order_id"]),
            policy_id=UUID(str(row["policy_id"])),
            reserved_notional=(
                reserved if reserved is not None else Decimal(str(row["reserved_notional"]))
            ),
            filled_exposure=(
                filled if filled is not None else Decimal(str(row["filled_exposure"]))
            ),
            filled_quantity=(
                filled_quantity
                if filled_quantity is not None
                else Decimal(str(row["filled_quantity"]))
            ),
            state=state if state is not None else str(row["state"]),
        )

    def _runner_exposure(
        self,
        connection: sqlite3.Connection,
        policy_row: Mapping[str, Any],
    ) -> RunnerExposureSnapshot:
        checkpoints = connection.execute(
            """
            SELECT checkpoint.open_exposure, checkpoint.source_digest
            FROM runner_exposure_checkpoint AS checkpoint
            JOIN runner_cap_policy AS policy ON policy.policy_id = checkpoint.policy_id
            WHERE policy.tenant_scope = ? AND policy.trading_mode = ? AND policy.runner_id = ?
            ORDER BY policy.policy_revision
            """,
            (
                policy_row["tenant_scope"],
                policy_row["trading_mode"],
                policy_row["runner_id"],
            ),
        ).fetchall()
        open_exposure = sum(
            (Decimal(str(checkpoint["open_exposure"])) for checkpoint in checkpoints),
            Decimal("0"),
        )
        rows = connection.execute(
            """
            SELECT reservation.reserved_notional FROM order_reservation AS reservation
            JOIN runner_cap_policy AS policy ON policy.policy_id = reservation.policy_id
            WHERE policy.tenant_scope = :team AND policy.trading_mode = :mode AND policy.runner_id = :runner
              AND reservation.state IN ('reserved', 'partially_filled', 'filled')
            UNION ALL
            SELECT probe.reserved_notional FROM runner_probe_reservation AS probe
            JOIN runner_cap_policy AS policy ON policy.policy_id = probe.policy_id
            WHERE policy.tenant_scope = :team AND policy.trading_mode = :mode AND policy.runner_id = :runner
              AND probe.released = 0
            """,
            {
                "team": policy_row["tenant_scope"],
                "mode": policy_row["trading_mode"],
                "runner": policy_row["runner_id"],
            },
        ).fetchall()
        reserved = sum(
            (Decimal(str(row["reserved_notional"])) for row in rows),
            Decimal("0"),
        )
        maximum = Decimal(str(policy_row["max_notional"]))
        total = open_exposure + reserved
        return RunnerExposureSnapshot(
            policy_id=UUID(str(policy_row["policy_id"])),
            open_exposure=open_exposure,
            reserved_notional=reserved,
            total_exposure=total,
            max_total_notional=maximum,
            within_policy=total <= maximum,
            source_digest=(
                str(checkpoints[0]["source_digest"])
                if len(checkpoints) == 1
                else _sha256_hex(
                    _canonical_json_bytes(
                        [str(checkpoint["source_digest"]) for checkpoint in checkpoints]
                    )
                )
                if checkpoints
                else None
            ),
        )

    @staticmethod
    def _adjust_exposure_checkpoint(
        connection: sqlite3.Connection,
        policy_id: str,
        delta: Decimal,
        recorded_at_ns: int,
        *,
        source_digest: str,
    ) -> None:
        row = connection.execute(
            """
            SELECT open_exposure FROM runner_exposure_checkpoint WHERE policy_id = ?
            """,
            (policy_id,),
        ).fetchone()
        current = Decimal(str(row["open_exposure"])) if row is not None else Decimal("0")
        updated = current + delta
        if updated < 0:
            raise RunnerStateAuthorityError("position reduction exceeds runner exposure checkpoint")
        connection.execute(
            """
            INSERT INTO runner_exposure_checkpoint (
                policy_id, open_exposure, reconstructed_at_ns, source_digest
            ) VALUES (?, ?, ?, ?)
            ON CONFLICT(policy_id) DO UPDATE SET
                open_exposure = excluded.open_exposure,
                reconstructed_at_ns = excluded.reconstructed_at_ns,
                source_digest = excluded.source_digest
            """,
            (
                policy_id,
                _decimal(updated, "open_exposure"),
                recorded_at_ns,
                source_digest,
            ),
        )

    @staticmethod
    def _reservation_event_fingerprint(payload: Mapping[str, Any]) -> str:
        return _sha256_hex(b"CUSTOS-RUNNER-ORDER-RESERVATION-V1\0" + _canonical_json_bytes(payload))

    def _reservation_event_replay(
        self,
        connection: sqlite3.Connection,
        event_id: str,
        payload: Mapping[str, Any],
    ) -> Mapping[str, Any] | None:
        event = _non_empty(event_id, "event_id")
        if payload.get("event_kind") in {
            "reserve",
            "replace",
            "fill",
            "position_reduction",
            "position_reduction_fifo",
        }:
            self._require_current_fill_identity(connection, str(payload["deployment_instance_id"]))
        fingerprint = self._reservation_event_fingerprint(payload)
        row = connection.execute(
            """
            SELECT event_fingerprint, outcome_json
            FROM runner_order_reservation_event WHERE event_id = ?
            """,
            (event,),
        ).fetchone()
        if row is None:
            return None
        if row["event_fingerprint"] != fingerprint:
            raise RunnerStateAuthorityError("order reservation event idempotency conflict")
        outcome = json.loads(str(row["outcome_json"]))
        if not isinstance(outcome, dict):
            raise RunnerStateDurabilityError("order reservation event outcome is corrupt")
        return outcome

    @staticmethod
    def _require_current_fill_identity(connection: sqlite3.Connection, instance: str) -> None:
        prefix = f"runner-order-reservation:{instance}:"
        rows = connection.execute(
            """
            SELECT event_id FROM runner_order_reservation_event
            WHERE deployment_instance_id = ?
              AND event_kind IN ('fill','position_reduction','position_reduction_fifo')
              AND event_id GLOB ?
            """,
            (instance, prefix + "*"),
        )
        for row in rows:
            source = str(row["event_id"])[len(prefix) :]
            if (
                re.fullmatch(
                    r"(?:fill|fill_reduce):fill-source-v1:(?:venue|engine):[0-9a-f]{64}:.+", source
                )
                is None
            ):
                raise RunnerStateAuthorityError(
                    "reservation fill identity requires reconciliation before continuing"
                )

    def _record_reservation_event(
        self,
        connection: sqlite3.Connection,
        event_id: str,
        payload: Mapping[str, Any],
        policy_id: str,
        outcome: OrderReservationSnapshot | RunnerExposureSnapshot,
        recorded_at_ns: int,
    ) -> None:
        if isinstance(outcome, OrderReservationSnapshot):
            document: dict[str, Any] = {
                "outcome_kind": "reservation",
                "deployment_instance_id": str(outcome.deployment_instance_id),
                "client_order_id": outcome.client_order_id,
                "policy_id": str(outcome.policy_id),
                "reserved_notional": _decimal(outcome.reserved_notional, "reserved_notional"),
                "filled_exposure": _decimal(outcome.filled_exposure, "filled_exposure"),
                "filled_quantity": _decimal(outcome.filled_quantity, "filled_quantity"),
                "state": outcome.state,
            }
            instance_id: str | None = str(outcome.deployment_instance_id)
            client_order_id: str | None = outcome.client_order_id
        else:
            document = {
                "outcome_kind": "exposure",
                "policy_id": str(outcome.policy_id),
                "open_exposure": _decimal(outcome.open_exposure, "open_exposure"),
                "reserved_notional": _decimal(outcome.reserved_notional, "reserved_notional"),
                "total_exposure": _decimal(outcome.total_exposure, "total_exposure"),
                "max_total_notional": _decimal(outcome.max_total_notional, "max_total_notional"),
                "within_policy": outcome.within_policy,
                "source_digest": outcome.source_digest,
            }
            instance_id = None
            client_order_id = None
        connection.execute(
            """
            INSERT INTO runner_order_reservation_event (
                event_id, event_kind, event_fingerprint, policy_id,
                deployment_instance_id, client_order_id, outcome_json, recorded_at_ns
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _non_empty(event_id, "event_id"),
                str(payload["event_kind"]),
                self._reservation_event_fingerprint(payload),
                policy_id,
                instance_id,
                client_order_id,
                _canonical_json_bytes(document).decode("utf-8"),
                recorded_at_ns,
            ),
        )

    @staticmethod
    def _reservation_from_document(
        value: Mapping[str, Any],
    ) -> OrderReservationSnapshot:
        if value.get("outcome_kind") != "reservation":
            raise RunnerStateDurabilityError("reservation idempotency outcome has the wrong type")
        return OrderReservationSnapshot(
            deployment_instance_id=UUID(str(value["deployment_instance_id"])),
            client_order_id=str(value["client_order_id"]),
            policy_id=UUID(str(value["policy_id"])),
            reserved_notional=Decimal(str(value["reserved_notional"])),
            filled_exposure=Decimal(str(value["filled_exposure"])),
            filled_quantity=Decimal(str(value["filled_quantity"])),
            state=str(value["state"]),
        )

    @staticmethod
    def _exposure_from_document(
        value: Mapping[str, Any],
    ) -> RunnerExposureSnapshot:
        if value.get("outcome_kind") != "exposure":
            raise RunnerStateDurabilityError("exposure idempotency outcome has the wrong type")
        return RunnerExposureSnapshot(
            policy_id=UUID(str(value["policy_id"])),
            open_exposure=Decimal(str(value["open_exposure"])),
            reserved_notional=Decimal(str(value["reserved_notional"])),
            total_exposure=Decimal(str(value["total_exposure"])),
            max_total_notional=Decimal(str(value["max_total_notional"])),
            within_policy=bool(value["within_policy"]),
            source_digest=(
                str(value["source_digest"]) if value.get("source_digest") is not None else None
            ),
        )

    async def record_exposure_checkpoint_reference(
        self,
        *,
        policy_id: str,
        open_exposure: str,
        reconstructed_at_ns: int,
        source_digest: str,
    ) -> None:
        _state_digest(source_digest, "source_digest")
        with self._outbox._connect() as connection:
            connection.execute(
                """
                INSERT INTO runner_exposure_checkpoint (
                    policy_id, open_exposure, reconstructed_at_ns, source_digest
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(policy_id) DO UPDATE SET
                    open_exposure = excluded.open_exposure,
                    reconstructed_at_ns = excluded.reconstructed_at_ns,
                    source_digest = excluded.source_digest
                """,
                (
                    _non_empty(policy_id, "policy_id"),
                    _non_empty(open_exposure, "open_exposure"),
                    reconstructed_at_ns,
                    source_digest,
                ),
            )

    async def load_durable_desired_command(
        self, deployment_instance_id: UUID
    ) -> DurableDesiredCommand:
        return await asyncio.to_thread(
            self._load_durable_desired_command,
            deployment_instance_id,
        )

    async def note_kept_command_unbound(
        self,
        identity: DurableDesiredCommandIdentity,
        *,
        binding_gap: str,
    ) -> bool:
        """Record that a kept command is still unbound; True the first time.

        A kept stop, pause or archive for an instance no capability binds can
        stay kept for good. The startup log says so once per command and
        reason, not at every restart; this note is what remembers it. It holds
        one row per instance, replaced by a newer generation or reason.
        """

        return await asyncio.to_thread(
            self._note_kept_command_unbound,
            identity,
            _non_empty(binding_gap, "binding_gap"),
        )

    def _note_kept_command_unbound(
        self,
        identity: DurableDesiredCommandIdentity,
        binding_gap: str,
    ) -> bool:
        instance = str(identity.deployment_instance_id)
        with self._outbox._connect() as connection:
            row = connection.execute(
                """
                SELECT generation, binding_gap FROM kept_command_unbound_notice
                WHERE deployment_instance_id = ?
                """,
                (instance,),
            ).fetchone()
            if (
                row is not None
                and int(row["generation"]) == identity.generation
                and row["binding_gap"] == binding_gap
            ):
                return False
            connection.execute(
                """
                INSERT INTO kept_command_unbound_notice (
                    deployment_instance_id, generation, binding_gap, noticed_at_ns
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(deployment_instance_id) DO UPDATE SET
                    generation = excluded.generation,
                    binding_gap = excluded.binding_gap,
                    noticed_at_ns = excluded.noticed_at_ns
                """,
                (instance, identity.generation, binding_gap, time.time_ns()),
            )
        return True

    async def list_recoverable_desired_command_identities(
        self,
    ) -> tuple[DurableDesiredCommandIdentity, ...]:
        return await asyncio.to_thread(self._list_recoverable_desired_command_identities)

    def _list_recoverable_desired_command_identities(
        self,
    ) -> tuple[DurableDesiredCommandIdentity, ...]:
        with self._outbox._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM desired_deployments
                WHERE desired_status IN ('recorded', 'applied')
                ORDER BY updated_at_ns, deployment_instance_id
                """
            ).fetchall()
        identities: list[DurableDesiredCommandIdentity] = []
        for row in rows:
            if row["tenant_id"] != self._tenant_id or row["runner_id"] != str(self._runner_id):
                raise RunnerStateAuthorityError(
                    "recoverable desired command differs from local tenant/runner scope"
                )
            try:
                document = json.loads(row["canonical_command"])
                deployment_spec = document["deployment_spec"]
                lifecycle_state = document["lifecycle_state"]
                strategy_id = UUID(str(deployment_spec["strategy_id"]))
            except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
                raise RunnerStateDurabilityError(
                    "recoverable desired command identity is corrupt"
                ) from error
            if lifecycle_state not in {"running", "paused", "stopped", "archived"}:
                raise RunnerStateDurabilityError(
                    "recoverable desired command lifecycle state is invalid"
                )
            # A running command is recovered whether or not it was applied before
            # the restart. A command that stops the instance is recovered only
            # while it is still recorded: one acknowledged while the instance was
            # unbound is applied and reported once a capability binds it, and
            # applying it marks it applied, so it is reported once.
            if lifecycle_state != "running" and row["desired_status"] != "recorded":
                continue
            if (
                str(document.get("deployment_instance_id")) != row["deployment_instance_id"]
                or str(document.get("deployment_spec_id")) != row["deployment_spec_id"]
                or document.get("deployment_spec_digest") != row["deployment_spec_digest"]
                or document.get("generation") != int(row["generation"])
            ):
                raise RunnerStateDurabilityError(
                    "recoverable desired command identity differs from normalized state"
                )
            identities.append(
                DurableDesiredCommandIdentity(
                    deployment_instance_id=UUID(row["deployment_instance_id"]),
                    deployment_spec_id=UUID(row["deployment_spec_id"]),
                    deployment_spec_digest=row["deployment_spec_digest"],
                    generation=int(row["generation"]),
                    trading_mode=row["trading_mode"],
                    strategy_id=strategy_id,
                    lifecycle_state=lifecycle_state,
                )
            )
        return tuple(identities)

    def _load_durable_desired_command(self, deployment_instance_id: UUID) -> DurableDesiredCommand:
        instance_id = _uuid(deployment_instance_id, "deployment_instance_id")
        with self._outbox._connect() as connection:
            row = connection.execute(
                "SELECT * FROM desired_deployments WHERE deployment_instance_id = ?",
                (instance_id,),
            ).fetchone()
        return self._decode_durable_desired_command(row, deployment_instance_id)

    def _decode_durable_desired_command(
        self, row, deployment_instance_id: UUID
    ) -> DurableDesiredCommand:
        from custos.contracts.crucible_runner_command import CrucibleRunnerDeploymentCommandV1

        if row is None:
            raise KeyError(str(deployment_instance_id))
        if row["tenant_id"] != self._tenant_id or row["runner_id"] != str(self._runner_id):
            raise RunnerStateAuthorityError(
                "durable desired command differs from local tenant/runner scope"
            )
        try:
            receipt = CommandVerificationReceipt(**json.loads(row["verification_receipt"]))
            command = CrucibleRunnerDeploymentCommandV1.model_validate_json(
                row["canonical_command"]
            )
        except (TypeError, ValueError, json.JSONDecodeError) as error:
            raise RunnerStateDurabilityError(
                "durable desired command or verification receipt is corrupt"
            ) from error
        exact_event_bytes = bytes(row["exact_event_bytes"])
        if (
            command.deployment_instance_id != deployment_instance_id
            or receipt.command_fingerprint != row["command_fingerprint"]
            or receipt.exact_subject != row["exact_subject"]
            or receipt.verified_event_bytes_sha256 != _sha256_hex(exact_event_bytes)
        ):
            raise RunnerStateDurabilityError("durable desired command verification bindings differ")
        object.__setattr__(command, "_exact_signed_event_bytes", exact_event_bytes)
        object.__setattr__(command, "_verified_subject", row["exact_subject"])
        object.__setattr__(command, "_command_fingerprint", receipt.command_fingerprint)
        return DurableDesiredCommand(
            command=command,
            command_fingerprint=row["command_fingerprint"],
            exact_subject=row["exact_subject"],
            verification_receipt=receipt,
        )

    async def record_refusal_pending_stop(
        self,
        *,
        delivery_id: str,
        verified: VerifiedRunnerCommand,
        outcome: Literal["retry_exhausted", "conflict"],
        reason_code: str,
        stage: Literal["stop", "sign"],
        attempts: int,
        running_generation: int | None = None,
        running_command_fingerprint: str | None = None,
    ) -> None:
        """Keep a refusal that cannot be signed yet, one per instance.

        A second record for the same instance replaces the first. The command's
        signed material is kept with it, so that a conflict, whose bytes are not
        the desired command's, can still be signed after a restart.
        """

        await asyncio.to_thread(
            self._record_refusal_pending_stop,
            delivery_id,
            verified,
            outcome,
            reason_code,
            stage,
            attempts,
            running_generation,
            running_command_fingerprint,
        )

    def _record_refusal_pending_stop(
        self,
        delivery_id: str,
        verified: VerifiedRunnerCommand,
        outcome: str,
        reason_code: str,
        stage: str,
        attempts: int,
        running_generation: int | None,
        running_command_fingerprint: str | None,
    ) -> None:
        if outcome not in {"retry_exhausted", "conflict"}:
            raise RunnerStateDurabilityError("pending refusal outcome is invalid")
        if stage not in {"stop", "sign"}:
            raise RunnerStateDurabilityError("pending refusal stage is invalid")
        if type(attempts) is not int or attempts < 1:
            raise RunnerStateDurabilityError("pending refusal attempts must be positive")
        command = verified.command
        material = self._validated_command_material(
            command,
            verified.command_fingerprint,
            verified.verification_receipt,
        )
        now = time.time_ns()
        with self._outbox._connect() as connection:
            connection.execute(
                f"""
                INSERT INTO {REFUSAL_PENDING_STOP_TABLE} (
                    deployment_instance_id, generation, command_fingerprint, delivery_id,
                    outcome, reason_code, stage, running_generation,
                    running_command_fingerprint, exact_subject, verification_receipt,
                    canonical_command, exact_event_bytes, attempts, recorded_at_ns,
                    updated_at_ns
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(deployment_instance_id) DO UPDATE SET
                    generation = excluded.generation,
                    command_fingerprint = excluded.command_fingerprint,
                    delivery_id = excluded.delivery_id,
                    outcome = excluded.outcome,
                    reason_code = excluded.reason_code,
                    stage = excluded.stage,
                    running_generation = excluded.running_generation,
                    running_command_fingerprint = excluded.running_command_fingerprint,
                    exact_subject = excluded.exact_subject,
                    verification_receipt = excluded.verification_receipt,
                    canonical_command = excluded.canonical_command,
                    exact_event_bytes = excluded.exact_event_bytes,
                    attempts = excluded.attempts,
                    updated_at_ns = excluded.updated_at_ns
                """,
                (
                    str(command.deployment_instance_id),
                    command.generation,
                    verified.command_fingerprint,
                    _non_empty(delivery_id, "delivery_id"),
                    outcome,
                    _non_empty(reason_code, "reason_code"),
                    stage,
                    running_generation,
                    running_command_fingerprint,
                    command.verified_subject,
                    material["verification_receipt"],
                    material["canonical_command"],
                    command.exact_signed_event_bytes,
                    attempts,
                    now,
                    now,
                ),
            )

    async def load_refusal_pending_stop(
        self, deployment_instance_id: UUID
    ) -> RefusalPendingStop | None:
        return await asyncio.to_thread(self._load_refusal_pending_stop, deployment_instance_id)

    def _load_refusal_pending_stop(self, deployment_instance_id: UUID) -> RefusalPendingStop | None:
        with self._outbox._connect() as connection:
            return self._pending_stop_on(connection, deployment_instance_id)

    def _pending_stop_on(
        self, connection: sqlite3.Connection, deployment_instance_id: UUID
    ) -> RefusalPendingStop | None:
        instance_id = _uuid(deployment_instance_id, "deployment_instance_id")
        row = connection.execute(
            f"SELECT * FROM {REFUSAL_PENDING_STOP_TABLE} WHERE deployment_instance_id = ?",
            (instance_id,),
        ).fetchone()
        return None if row is None else self._decode_refusal_pending_stop(row)

    async def list_refusal_pending_stops(
        self,
    ) -> tuple[RefusalPendingStop | UnreadableRefusalPendingStop, ...]:
        return await asyncio.to_thread(self._list_refusal_pending_stops)

    def _list_refusal_pending_stops(
        self,
    ) -> tuple[RefusalPendingStop | UnreadableRefusalPendingStop, ...]:
        with self._outbox._connect() as connection:
            # This connection belongs only to this scan. Leave SQL failures fatal.
            connection.text_factory = _pending_stop_text
            rows = connection.execute(
                f"SELECT * FROM {REFUSAL_PENDING_STOP_TABLE} "
                "ORDER BY recorded_at_ns, deployment_instance_id"
            ).fetchall()
        pending: list[RefusalPendingStop | UnreadableRefusalPendingStop] = []
        for row in rows:
            try:
                pending.append(self._decode_refusal_pending_stop(row))
            except RunnerStateDurabilityError:
                pending.append(self._unreadable_refusal_pending_stop(row))
        return tuple(pending)

    def _unreadable_refusal_pending_stop(self, row: sqlite3.Row) -> UnreadableRefusalPendingStop:
        """Corroborate the row key before excluding a single instance from recovery.

        These identities can only prevent recovery. They never reconstruct a command,
        permit a signature or authorize removal of the row. A disagreement or the
        loss of both copies still stops startup before any pending outcome is settled.
        """

        instance = row["deployment_instance_id"]
        try:
            parsed = UUID(str(instance))
        except ValueError as error:
            raise RunnerStateDurabilityError("pending refusal instance is invalid") from error
        if not parsed.int or str(parsed) != instance:
            raise RunnerStateDurabilityError("pending refusal instance is invalid")
        expected = {
            "deployment_instance_id": instance,
            "tenant_id": self._tenant_id,
            "runner_id": str(self._runner_id),
        }
        found = False
        for field in ("canonical_command", "exact_event_bytes"):
            try:
                document = json.loads(row[field])
            except (TypeError, ValueError):
                continue
            if not isinstance(document, dict):
                continue
            if field == "exact_event_bytes":
                if (
                    document.get("aggregate_id", instance) != instance
                    or document.get("tenant_id", self._tenant_id) != self._tenant_id
                ):
                    raise RunnerStateDurabilityError("pending refusal event ownership differs")
                document = document.get("payload")
            if not isinstance(document, dict):
                continue
            if any(key in document and document[key] != value for key, value in expected.items()):
                raise RunnerStateDurabilityError("pending refusal ownership differs")
            if expected.keys() <= document.keys():
                found = True
        if not found:
            raise RunnerStateDurabilityError("pending refusal ownership is unknown")
        return UnreadableRefusalPendingStop(parsed)

    async def delete_refusal_pending_stop(self, verified: VerifiedRunnerCommand) -> bool:
        """Drop the instance's pending refusal if it is this command's; True if it was."""

        return await asyncio.to_thread(self._delete_refusal_pending_stop, verified)

    def _delete_refusal_pending_stop(self, verified: VerifiedRunnerCommand) -> bool:
        with self._outbox._connect() as connection:
            cursor = connection.execute(
                f"""
                DELETE FROM {REFUSAL_PENDING_STOP_TABLE}
                WHERE deployment_instance_id = ? AND generation = ?
                  AND command_fingerprint = ?
                """,
                (
                    str(verified.command.deployment_instance_id),
                    verified.command.generation,
                    verified.command_fingerprint,
                ),
            )
        return cursor.rowcount == 1

    def _decode_refusal_pending_stop(self, row: sqlite3.Row) -> RefusalPendingStop:
        from custos.contracts.crucible_runner_command import CrucibleRunnerDeploymentCommandV1

        if any(value is _INVALID_PENDING_TEXT for value in row):
            raise RunnerStateDurabilityError("pending refusal contains unreadable text")
        for field in ("delivery_id", "reason_code"):
            if not isinstance(row[field], str) or not row[field].strip():
                raise RunnerStateDurabilityError("pending refusal metadata is corrupt")
        if row["outcome"] not in {"retry_exhausted", "conflict"} or row["stage"] not in {
            "stop",
            "sign",
        }:
            raise RunnerStateDurabilityError("pending refusal disposition is corrupt")
        try:
            receipt = CommandVerificationReceipt(**json.loads(row["verification_receipt"]))
            command = CrucibleRunnerDeploymentCommandV1.model_validate_json(
                row["canonical_command"]
            )
        except (TypeError, ValueError, json.JSONDecodeError) as error:
            raise RunnerStateDurabilityError("pending refusal command is corrupt") from error
        exact_event_bytes = row["exact_event_bytes"]
        if not isinstance(exact_event_bytes, bytes):
            raise RunnerStateDurabilityError("pending refusal event is corrupt")
        for field in ("generation", "running_generation", "attempts"):
            value = row[field]
            if field == "running_generation" and value is None:
                continue
            if type(value) is not int or value < 1:
                raise RunnerStateDurabilityError("pending refusal counter is corrupt")
        if (
            command.tenant_id != self._tenant_id
            or command.runner_id != self._runner_id
            or str(command.deployment_instance_id) != row["deployment_instance_id"]
            or command.generation != row["generation"]
            or receipt.command_fingerprint != row["command_fingerprint"]
            or receipt.exact_subject != row["exact_subject"]
            or receipt.verified_event_bytes_sha256 != _sha256_hex(exact_event_bytes)
        ):
            raise RunnerStateDurabilityError("pending refusal verification bindings differ")
        object.__setattr__(command, "_exact_signed_event_bytes", exact_event_bytes)
        object.__setattr__(command, "_verified_subject", row["exact_subject"])
        object.__setattr__(command, "_command_fingerprint", receipt.command_fingerprint)
        return RefusalPendingStop(
            delivery_id=row["delivery_id"],
            verified=VerifiedRunnerCommand(
                command=command,
                command_fingerprint=receipt.command_fingerprint,
                verification_receipt=receipt,
            ),
            outcome=row["outcome"],
            reason_code=row["reason_code"],
            stage=row["stage"],
            running_generation=row["running_generation"],
            running_command_fingerprint=row["running_command_fingerprint"],
            attempts=row["attempts"],
        )

    async def check_terminal_outcome_committable(
        self,
        *,
        verified: VerifiedRunnerCommand,
        outcome: Literal["retry_exhausted", "conflict"],
        reject_if_applied: bool = True,
    ) -> None:
        """Raise what committing this refusal would raise on the desired command, now.

        Read-only. A refusal is signed only after the instance's node is stopped,
        and the stop cannot be undone: one the store would then refuse to commit
        (a command never recorded, one a later command replaced) must not stop it.
        """

        await asyncio.to_thread(
            self._check_terminal_outcome_committable, verified, outcome, reject_if_applied
        )

    def _check_terminal_outcome_committable(
        self,
        verified: VerifiedRunnerCommand,
        outcome: str,
        reject_if_applied: bool,
    ) -> None:
        command = verified.command
        with self._outbox._connect() as connection:
            desired = connection.execute(
                "SELECT * FROM desired_deployments WHERE deployment_instance_id = ?",
                (str(command.deployment_instance_id),),
            ).fetchone()
            applied = None
            if reject_if_applied and outcome == "retry_exhausted":
                applied = connection.execute(
                    """
                    SELECT 1 FROM command_outcomes
                    WHERE deployment_instance_id = ? AND generation = ?
                      AND command_fingerprint = ? AND outcome = 'applied'
                    LIMIT 1
                    """,
                    (
                        str(command.deployment_instance_id),
                        command.generation,
                        verified.command_fingerprint,
                    ),
                ).fetchone()
        if desired is None:
            raise RunnerStateDurabilityError("verified outcome requires a durable desired command")
        self._require_desired_authority(desired, command)
        if outcome == "conflict":
            if (
                int(desired["generation"]) != command.generation
                or desired["command_fingerprint"] == verified.command_fingerprint
            ):
                raise RunnerStateDurabilityError("conflict outcome lacks a durable conflict")
            return
        _require_not_superseded(
            desired, verified, "verified outcome belongs to a superseded command"
        )
        if (
            int(desired["generation"]) != command.generation
            or desired["command_fingerprint"] != verified.command_fingerprint
        ):
            raise RunnerStateDurabilityError(
                "verified outcome differs from the current desired command"
            )
        if applied is not None:
            raise RunnerStateDurabilityError(
                "retry-exhausted outcome cannot overwrite an already applied command"
            )

    def platform_process_snapshot(
        self, authority: EngineLifecycleAuthority
    ) -> PlatformProcessSnapshot:
        """Read signed desired and storage progress at the same SQLite snapshot."""
        with self._outbox._platform_storage_read() as (connection, storage):
            return self._platform_process_snapshot_on(connection, storage, authority)

    def platform_process_snapshot_on_control(
        self, connection: sqlite3.Connection, authority: EngineLifecycleAuthority
    ) -> PlatformProcessSnapshot:
        if connection is None or connection is not self._outbox._opening_control.connection:
            raise PlatformFenceError("platform_storage_identity_invalid")
        try:
            storage = self._outbox._platform_storage_snapshot_on(
                connection, self._outbox.path.lstat()
            )
        except (OSError, sqlite3.Error, ValueError, TypeError) as error:
            raise PlatformFenceError("platform_storage_unavailable") from error
        return self._platform_process_snapshot_on(connection, storage, authority)

    def require_ledger_context_on(
        self,
        connection: sqlite3.Connection,
        *,
        outbox: RunnerFactOutbox,
        opened_storage: PlatformStorageSnapshot,
        authority: EngineLifecycleAuthority,
    ) -> PlatformProcessSnapshot:
        """Read this transaction's current desired; do not publish its provisional watermark.

        The caller supplies its primary connection and opening stamp. A final
        capture writer must acquire its ledger owner before BEGIN IMMEDIATE and
        compare the returned context to that owner's frozen capture binding.
        This read neither opens another snapshot nor advances owner state.
        """
        if outbox is not self._outbox:
            raise RunnerStateAuthorityError("ledger outbox differs from this Store")
        if (
            type(connection) is not sqlite3.Connection
            or not connection.in_transaction
            or connection.row_factory is not sqlite3.Row
        ):
            raise RunnerStateAuthorityError("ledger requires a controlled active connection")
        databases = connection.execute("PRAGMA database_list").fetchall()
        main = [row for row in databases if row[1] == "main"]
        if len(main) != 1 or not main[0][2] or Path(main[0][2]).resolve() != outbox.path:
            raise RunnerStateAuthorityError("ledger connection opens a different database")
        if any(row[1] not in {"main", "temp"} for row in databases):
            raise RunnerStateAuthorityError("ledger connection has an attached database")
        if connection.execute("SELECT 1 FROM temp.sqlite_master LIMIT 1").fetchone() is not None:
            raise RunnerStateAuthorityError("ledger connection has a temporary schema")
        if (
            not isinstance(opened_storage, PlatformStorageSnapshot)
            or opened_storage.path != outbox.path
        ):
            raise RunnerStateAuthorityError("ledger opening storage stamp differs")
        try:
            identity = outbox.path.lstat()
        except OSError as error:
            raise PlatformFenceError("platform_storage_unavailable") from error
        if (identity.st_dev, identity.st_ino) != opened_storage.file_identity:
            raise PlatformFenceError("platform_storage_replaced")
        current = outbox._platform_storage_snapshot_on(connection, identity)
        if (
            current.store_id != opened_storage.store_id
            or current.mutation_seq < opened_storage.mutation_seq
        ):
            raise RunnerStateDurabilityError(
                "ledger transaction storage identity or progress differs"
            )
        return self._platform_process_snapshot_on(connection, current, authority)

    def _platform_process_snapshot_on(
        self,
        connection: sqlite3.Connection,
        storage: PlatformStorageSnapshot,
        authority: EngineLifecycleAuthority,
    ) -> PlatformProcessSnapshot:
        context = self._platform_context(connection, authority)
        return self._platform_snapshot_for_context(connection, storage, context)

    @staticmethod
    def _platform_snapshot_for_context(connection, storage, context) -> PlatformProcessSnapshot:
        authority = context.authority
        mirrors = tuple(
            PlatformProcessBinding(
                UUID(row["owner_id"]),
                UUID(row["registry_id"]),
                row["process_epoch"],
                bytes(row["aliases"]),
                bytes(row["context"]),
                bytes(row["adapter_binding"]),
            )
            for row in connection.execute("SELECT * FROM platform_process_bindings")
        )
        head = connection.execute(
            "SELECT owner_id FROM platform_process_heads WHERE instance_id=?",
            (str(authority.deployment_instance_id),),
        ).fetchone()
        return PlatformProcessSnapshot(storage, context, mirrors, UUID(head[0]) if head else None)

    def platform_storage_snapshot(self) -> PlatformStorageSnapshot:
        return self._outbox.platform_storage_snapshot()

    def _platform_verified_desired(self, connection, instance_id):
        from custos.contracts.crucible_runner_command import CrucibleRunnerDeploymentCommandV1
        from custos.core.runner_command_intake import compute_command_fingerprint

        row = connection.execute(
            "SELECT * FROM desired_deployments WHERE deployment_instance_id=?",
            (str(instance_id),),
        ).fetchone()
        desired = self._decode_durable_desired_command(row, instance_id)
        exact = desired.command.exact_signed_event_bytes
        observed = CrucibleRunnerDeploymentCommandV1.model_validate(json.loads(exact)["payload"])
        expected_subject = (
            f"crucible.runner.command.v1.{observed.tenant_id}.{observed.runner_id}.{observed.mode}"
        )
        if (
            observed.model_dump(mode="json") != desired.command.model_dump(mode="json")
            or desired.exact_subject != expected_subject
            or compute_command_fingerprint(
                subject=desired.exact_subject, verified_exact_event_bytes=exact
            )
            != desired.command_fingerprint
        ):
            raise PlatformFenceError("platform_desired_invalid")
        return desired

    def _platform_context(self, connection, authority):
        try:
            desired = self._platform_verified_desired(connection, authority.deployment_instance_id)
            context = PlatformProcessContext.from_durable_desired(desired)
            if context.authority != authority:
                raise PlatformFenceError("platform_desired_stale")
            self._opening_gate_state(connection, authority)
            return context
        except (
            RunnerStateAuthorityError,
            RunnerStateDurabilityError,
            KeyError,
            ValueError,
            TypeError,
        ) as error:
            raise PlatformFenceError("platform_desired_invalid") from error

    def papertrade_stop_recovery_snapshot(self, verified) -> PlatformProcessSnapshot | None:
        """Resolve original confirmed Papertrade ownership under the current signed STOP."""
        from custos.core.opening_release_state import _verified_ack
        from custos.core.platform_process_identity import canonical_platform_bytes

        command = verified.command
        instance = command.deployment_instance_id
        if command.trading_mode != "live" or command.lifecycle_state != "stopped":
            return None
        with self._outbox._connect() as connection:
            connection.execute("BEGIN")
            desired = self._platform_verified_desired(connection, instance)
            if (
                desired.command_fingerprint != verified.command_fingerprint
                or desired.command.exact_signed_event_bytes != command.exact_signed_event_bytes
            ):
                raise RunnerStateSupersededError("Papertrade STOP is no longer current")
            status = connection.execute(
                "SELECT desired_status FROM desired_deployments WHERE deployment_instance_id=?",
                (str(instance),),
            ).fetchone()
            if status["desired_status"] == "applied":
                return None
            confirmed = connection.execute(
                """
                SELECT a.*, b.context AS confirmed_context
                FROM runner_opening_acknowledgements AS a
                JOIN runner_opening_confirmations AS c USING(release_id)
                LEFT JOIN platform_process_bindings AS b
                  ON b.owner_id=c.owner_id AND b.process_epoch=c.process_epoch
                 AND b.instance_id=a.instance_id
                WHERE a.instance_id=? AND a.generation<?
                ORDER BY a.generation DESC, a.release_id
                """,
                (str(instance), command.generation),
            )
            for row in confirmed:
                _, payload = _verified_ack(self._identity, row)
                batch = json.loads(payload)
                if (
                    batch["tenant_id"] != command.tenant_id
                    or batch["runner_id"] != str(command.runner_id)
                    or batch["deployment_spec_id"] != str(command.deployment_spec_id)
                    or batch["deployment_spec_digest"] != command.deployment_spec_digest
                ):
                    raise PlatformFenceError("platform_storage_binding_differs")
                spec = command.to_runtime_spec().model_dump(mode="json")
                spec["lifecycle_state"] = "running"
                spec["generation"] = row["generation"]
                original = PlatformProcessContext(
                    command.tenant_id,
                    command.runner_id,
                    EngineLifecycleAuthority.from_spec(spec),
                    row["command_fingerprint"],
                    canonical_platform_bytes(spec),
                )
                if row["confirmed_context"] is None or (
                    bytes(row["confirmed_context"]) != original.binding_bytes
                ):
                    raise PlatformFenceError("platform_storage_binding_differs")
                return self.papertrade_stop_snapshot_on(connection, original, verified)
        return None

    def papertrade_stop_snapshot_on(
        self, connection, original, verified
    ) -> PlatformProcessSnapshot:
        """Preserve the old physical context while proving the current signed STOP."""
        return self._papertrade_stop_snapshot_on(connection, original, verified, status="recorded")

    def papertrade_applied_stop_snapshot(self, original, verified) -> PlatformProcessSnapshot:
        """Resolve the physical source of the current, durably applied STOP."""
        with self._outbox._platform_storage_read() as (connection, _):
            return self._papertrade_stop_snapshot_on(
                connection, original, verified, status="applied"
            )

    def load_papertrade_return_commands(
        self, instance: UUID
    ) -> tuple[PlatformProcessContext, VerifiedRunnerCommand]:
        """Recover the applied STOP and its original running context from retained authority."""
        with self._outbox._platform_storage_read() as (connection, _):
            desired = self._platform_verified_desired(connection, instance)
            mirror = connection.execute(
                """
                SELECT binding.context FROM platform_process_heads AS head
                JOIN platform_process_bindings AS binding USING(owner_id)
                WHERE head.instance_id=? AND binding.instance_id=head.instance_id
                """,
                (str(instance),),
            ).fetchone()
            if mirror is None:
                raise PlatformFenceError("platform_stop_evidence_unavailable")
            original = PlatformProcessContext.from_binding_bytes(bytes(mirror["context"]))
            if original.authority.deployment_instance_id != instance:
                raise PlatformFenceError("platform_storage_binding_differs")
            stop = VerifiedRunnerCommand(
                desired.command, desired.command_fingerprint, desired.verification_receipt
            )
            self._papertrade_stop_snapshot_on(connection, original, stop, status="applied")
            return original, stop

    def _papertrade_stop_snapshot_on(
        self, connection, original, verified, *, status: Literal["recorded", "applied"]
    ) -> PlatformProcessSnapshot:
        authority = original.authority
        instance = authority.deployment_instance_id
        desired = self._platform_verified_desired(connection, instance)
        desired_row = connection.execute(
            "SELECT desired_status FROM desired_deployments WHERE deployment_instance_id=?",
            (str(instance),),
        ).fetchone()
        command = desired.command
        if (
            original.spec["connector"] != "papertrade"
            or authority.trading_mode != "live"
            or command.lifecycle_state != "stopped"
            or not _is_same_spec_successor(
                command, authority, tenant_id=original.tenant_id, runner_id=original.runner_id
            )
            or json.loads(command.exact_signed_event_bytes)["event_type"]
            != f"DeploymentInstanceDesiredStateChanged.{command.runner_id}.{instance}"
            or desired.command_fingerprint != verified.command_fingerprint
            or command.exact_signed_event_bytes != verified.command.exact_signed_event_bytes
            or desired_row["desired_status"] != status
        ):
            raise PlatformFenceError("platform_desired_stale")
        terminal = EngineLifecycleAuthority.from_verified_command(verified)
        if self._opening_gate_state(connection, terminal) != "revoked":
            raise PlatformFenceError("platform_desired_stale")
        if status == "applied":
            self._require_papertrade_stop_outcome(connection, desired)
        storage = self._outbox._platform_storage_snapshot_on(connection, self._outbox.path.lstat())
        return self._platform_snapshot_for_context(connection, storage, original)

    @staticmethod
    def _require_papertrade_stop_outcome(connection, desired) -> None:
        command = desired.command
        outcome = connection.execute(
            """
            SELECT 1
            FROM applied_deployments AS applied
            JOIN runner_stop_terminal AS terminal
                USING (deployment_instance_id, generation, command_fingerprint)
            JOIN command_outcomes AS receipt
                USING (deployment_instance_id, generation, command_fingerprint)
            LEFT JOIN runner_stop_pending_reap AS pending USING (deployment_instance_id)
            WHERE applied.deployment_instance_id=?
              AND applied.generation=? AND applied.command_fingerprint=?
              AND applied.deployment_spec_id=? AND applied.deployment_spec_digest=?
              AND applied.observed_status='stopped' AND applied.engine_handle IS NULL
              AND applied.quarantine_reason IS NULL
              AND terminal.outcome='applied' AND pending.deployment_instance_id IS NULL
              AND receipt.tenant_id=? AND receipt.runner_id=? AND receipt.trading_mode='live'
              AND receipt.exact_subject=? AND receipt.outcome='applied'
              AND receipt.durable_disposition='ack' AND receipt.lifecycle_batch_id IS NOT NULL
            """,
            (
                str(command.deployment_instance_id),
                command.generation,
                desired.command_fingerprint,
                str(command.deployment_spec_id),
                command.deployment_spec_digest,
                command.tenant_id,
                str(command.runner_id),
                desired.exact_subject,
            ),
        ).fetchone()
        if outcome is None:
            raise PlatformFenceError("platform_desired_stale")

    def _record_platform_process_binding(
        self, account, registry_id, owner_id, epoch, *, recovery_stop=None
    ) -> None:
        with self._outbox._platform_storage_read(write=True) as (connection, _):
            context = (
                self._platform_context(connection, account.context.authority)
                if recovery_stop is None
                else self.papertrade_stop_snapshot_on(
                    connection, account.context, recovery_stop
                ).context
            )
            if context.binding_bytes != account.context.binding_bytes:
                raise PlatformFenceError("platform_desired_stale")
            instance = str(context.authority.deployment_instance_id)
            connection.execute(
                "INSERT INTO platform_process_bindings VALUES(?,?,?,?,?,?,?)",
                (
                    str(owner_id),
                    str(registry_id),
                    epoch,
                    instance,
                    account.aliases_bytes,
                    context.binding_bytes,
                    account.adapter_binding,
                ),
            )
            connection.execute(
                "INSERT INTO platform_process_heads VALUES(?,?) ON CONFLICT(instance_id) "
                "DO UPDATE SET owner_id=excluded.owner_id",
                (instance, str(owner_id)),
            )

    async def load_artifact_activation(
        self,
        *,
        command: Any,
        activation_id: str,
        artifact_identity_digest: str,
        artifact_authority_digest: str,
    ) -> Mapping[str, Any] | None:
        return await asyncio.to_thread(
            self._load_artifact_activation,
            command,
            activation_id,
            artifact_identity_digest,
            artifact_authority_digest,
        )

    def _load_artifact_activation(
        self,
        command: Any,
        activation_id: str,
        artifact_identity_digest: str,
        artifact_authority_digest: str,
    ) -> Mapping[str, Any] | None:
        activation = _non_empty(activation_id, "activation_id")
        _state_digest(artifact_identity_digest, "artifact_identity_digest")
        _state_digest(artifact_authority_digest, "artifact_authority_digest")
        with self._outbox._connect() as connection:
            desired = connection.execute(
                "SELECT * FROM desired_deployments WHERE deployment_instance_id = ?",
                (str(command.deployment_instance_id),),
            ).fetchone()
            if desired is None:
                raise RunnerStateDurabilityError(
                    "artifact activation lookup requires a durable desired command"
                )
            self._require_desired_authority(desired, command)
            row = connection.execute(
                "SELECT * FROM artifact_activation WHERE activation_id = ?",
                (activation,),
            ).fetchone()
            if row is None:
                return None
            expected = (
                str(command.deployment_instance_id),
                str(command.deployment_spec_id),
                command.deployment_spec_digest,
                command.generation,
                artifact_identity_digest,
                artifact_authority_digest,
            )
            actual = (
                row["deployment_instance_id"],
                row["deployment_spec_id"],
                row["deployment_spec_digest"],
                row["generation"],
                row["artifact_identity_digest"],
                row["artifact_authority_digest"],
            )
            if actual != expected:
                raise RunnerStateDurabilityError(
                    "artifact activation id is bound to different verified evidence"
                )
            return {
                "state": row["state"],
                "quarantine_reason": row["quarantine_reason"],
            }

    async def stage_artifact_activation(
        self,
        *,
        command: Any,
        activation_id: str,
        artifact_identity_digest: str,
        artifact_authority_digest: str,
    ) -> None:
        await asyncio.to_thread(
            self._stage_artifact_activation,
            command,
            activation_id,
            artifact_identity_digest,
            artifact_authority_digest,
        )

    def _stage_artifact_activation(
        self,
        command: Any,
        activation_id: str,
        artifact_identity_digest: str,
        artifact_authority_digest: str,
    ) -> None:
        activation = _non_empty(activation_id, "activation_id")
        _state_digest(artifact_identity_digest, "artifact_identity_digest")
        _state_digest(artifact_authority_digest, "artifact_authority_digest")
        with self._outbox._connect() as connection:
            desired = connection.execute(
                "SELECT * FROM desired_deployments WHERE deployment_instance_id = ?",
                (str(command.deployment_instance_id),),
            ).fetchone()
            if desired is None:
                raise RunnerStateDurabilityError(
                    "artifact activation requires a durable desired command"
                )
            self._require_desired_authority(desired, command)
            existing = connection.execute(
                "SELECT * FROM artifact_activation WHERE activation_id = ?",
                (activation,),
            ).fetchone()
            expected = (
                str(command.deployment_instance_id),
                str(command.deployment_spec_id),
                command.deployment_spec_digest,
                command.generation,
                artifact_identity_digest,
                artifact_authority_digest,
            )
            if existing is not None:
                actual = (
                    existing["deployment_instance_id"],
                    existing["deployment_spec_id"],
                    existing["deployment_spec_digest"],
                    existing["generation"],
                    existing["artifact_identity_digest"],
                    existing["artifact_authority_digest"],
                )
                if actual != expected:
                    raise RunnerStateDurabilityError(
                        "artifact activation id is bound to different verified evidence"
                    )
                return
            connection.execute(
                """
                INSERT INTO artifact_activation (
                    activation_id, deployment_instance_id, deployment_spec_id,
                    deployment_spec_digest, generation, artifact_identity_digest,
                    artifact_authority_digest, state, quarantine_reason,
                    activated_at_ns, updated_at_ns
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'staged', NULL, NULL, ?)
                """,
                (activation, *expected, time.time_ns()),
            )

    async def mark_artifact_activation_active(
        self,
        *,
        command: Any,
        activation_id: str,
    ) -> None:
        await asyncio.to_thread(
            self._mark_artifact_activation_active,
            command,
            activation_id,
        )

    def _mark_artifact_activation_active(
        self,
        command: Any,
        activation_id: str,
    ) -> None:
        now = time.time_ns()
        with self._outbox._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE artifact_activation
                SET state = 'active', quarantine_reason = NULL,
                    activated_at_ns = ?, updated_at_ns = ?
                WHERE activation_id = ? AND deployment_instance_id = ?
                  AND deployment_spec_id = ? AND generation = ?
                  AND state = 'staged'
                """,
                (
                    now,
                    now,
                    _non_empty(activation_id, "activation_id"),
                    str(command.deployment_instance_id),
                    str(command.deployment_spec_id),
                    command.generation,
                ),
            )
            if cursor.rowcount != 1:
                raise RunnerStateDurabilityError(
                    "artifact activation is absent, already terminal, or differs"
                )

    async def quarantine_artifact_activation(
        self,
        *,
        command: Any,
        activation_id: str,
        reason: str,
    ) -> None:
        await asyncio.to_thread(
            self._quarantine_artifact_activation,
            command,
            activation_id,
            reason,
        )

    def _quarantine_artifact_activation(
        self,
        command: Any,
        activation_id: str,
        reason: str,
    ) -> None:
        with self._outbox._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE artifact_activation
                SET state = 'quarantined', quarantine_reason = ?, updated_at_ns = ?
                WHERE activation_id = ? AND deployment_instance_id = ?
                  AND deployment_spec_id = ? AND generation = ?
                """,
                (
                    _non_empty(reason, "quarantine_reason"),
                    time.time_ns(),
                    _non_empty(activation_id, "activation_id"),
                    str(command.deployment_instance_id),
                    str(command.deployment_spec_id),
                    command.generation,
                ),
            )
            if cursor.rowcount != 1:
                raise RunnerStateDurabilityError("artifact activation is absent")

    def _validated_command_material(
        self,
        command: Any,
        command_fingerprint: str,
        verification_receipt: CommandVerificationReceipt,
    ) -> dict[str, str]:
        if command.tenant_id != self._tenant_id or command.runner_id != self._runner_id:
            raise RunnerStateAuthorityError(
                "verified command differs from the local tenant/runner scope"
            )
        expected_fingerprint = compute_command_fingerprint(
            subject=command.verified_subject,
            verified_exact_event_bytes=command.exact_signed_event_bytes,
        )
        if (
            command_fingerprint != expected_fingerprint
            or verification_receipt.command_fingerprint != expected_fingerprint
            or verification_receipt.exact_subject != command.verified_subject
            or command.command_fingerprint != expected_fingerprint
            or verification_receipt.verified_event_bytes_sha256
            != _sha256_hex(command.exact_signed_event_bytes)
        ):
            raise RunnerStateDurabilityError(
                "verified command receipt differs from exact command bytes"
            )
        event = json.loads(command.exact_signed_event_bytes)
        event_id = _uuid(event.get("event_id"), "command_event_id")
        return {
            "event_id": event_id,
            "verification_receipt": _canonical_json_bytes(asdict(verification_receipt)).decode(
                "utf-8"
            ),
            "canonical_command": _canonical_json_bytes(command.model_dump(mode="json")).decode(
                "utf-8"
            ),
        }

    def _authority_for_verified(
        self,
        verified: VerifiedRunnerCommand,
    ) -> RunnerFactAuthority:
        authority = self._authority_resolver(verified)
        command = verified.command
        if (
            authority.tenant_id != self._tenant_id
            or authority.tenant_id != command.tenant_id
            or authority.trading_mode != command.trading_mode
            or authority.runner_id != self._runner_id
            or authority.runner_id != command.runner_id
            or authority.deployment_instance_id != command.deployment_instance_id
            or authority.deployment_spec_id != command.deployment_spec_id
            or authority.deployment_spec_digest != command.deployment_spec_digest
            or authority.generation != command.generation
        ):
            raise RunnerStateAuthorityError(
                "RunnerFact authority differs from verified command fencing"
            )
        return authority

    def _require_desired_authority(self, row: sqlite3.Row, command: Any) -> None:
        if (
            row["tenant_id"] != command.tenant_id
            or row["trading_mode"] != command.trading_mode
            or row["runner_id"] != str(command.runner_id)
        ):
            raise RunnerStateAuthorityError(
                "deployment instance desired state belongs to a different authority"
            )


def _is_same_spec_successor(
    command: Any, authority: EngineLifecycleAuthority, *, tenant_id: str, runner_id: UUID
) -> bool:
    """Whether ``command`` is a later signed command for the node ``authority`` names.

    Same instance, tenant, mode, runner and deployment spec, a strictly higher
    generation, and the signed event naming this runner and instance. A command for
    another spec is not a successor: a platform never sends one for the same instance,
    and a node must not keep trading under it. The signed event must be a deployment
    lifecycle event for this runner and instance; a Papertrade opening start is not."""
    instance = authority.deployment_instance_id
    event = json.loads(command.exact_signed_event_bytes)
    return (
        str(command.deployment_instance_id) == str(instance)
        and command.tenant_id == tenant_id
        and str(command.runner_id) == str(runner_id)
        and command.trading_mode == authority.trading_mode
        and str(command.deployment_spec_id) == str(authority.deployment_spec_id)
        and command.deployment_spec_digest == authority.deployment_spec_digest
        and command.generation > authority.generation
        and event.get("event_type")
        in {
            f"{kind}.{command.runner_id}.{instance}"
            for kind in ("DeploymentInstanceDesiredStateChanged", "DeploymentSpecReadyForRunner")
        }
    )


def _require_not_superseded(
    desired: sqlite3.Row, verified: VerifiedRunnerCommand, message: str
) -> None:
    """Raise RunnerStateSupersededError when a later command replaced this one.

    Later means a higher generation, or the same generation with other bytes; a
    desired command older than this one is a different failure and is left to the
    caller.
    """

    generation = int(desired["generation"])
    if generation > verified.command.generation or (
        generation == verified.command.generation
        and desired["command_fingerprint"] != verified.command_fingerprint
    ):
        raise RunnerStateSupersededError(message)


def command_lifecycle_event_id(
    *,
    tenant_id: str,
    trading_mode: str,
    runner_id: UUID,
    deployment_instance_id: UUID,
    deployment_spec_id: UUID,
    deployment_spec_digest: str,
    generation: int,
    lifecycle_state: str,
    command_fingerprint: str,
    outcome: str,
) -> UUID:
    if trading_mode not in {"live", "sandbox", "testnet"}:
        raise RunnerStateDurabilityError("command lifecycle trading mode is invalid")
    if generation < 1:
        raise RunnerStateDurabilityError("command lifecycle generation must be positive")
    if lifecycle_state not in {"running", "paused", "stopped", "archived"}:
        raise RunnerStateDurabilityError("command lifecycle state is invalid")
    if outcome not in {"applied", "conflict", "stale", "retry_exhausted"}:
        raise RunnerStateDurabilityError("command lifecycle outcome is invalid")
    spec_digest = _state_digest(deployment_spec_digest, "deployment_spec_digest")
    fingerprint = _state_digest(command_fingerprint, "command_fingerprint")
    return runner_fact_event_id(
        "deployment_lifecycle",
        _non_empty(tenant_id, "tenant_id"),
        trading_mode,
        _uuid(runner_id, "runner_id"),
        _uuid(deployment_instance_id, "deployment_instance_id"),
        _uuid(deployment_spec_id, "deployment_spec_id"),
        spec_digest,
        generation,
        lifecycle_state,
        fingerprint,
        outcome,
    )


def _command_lifecycle_fact(
    *,
    authority: RunnerFactAuthority,
    command_fingerprint: str,
    outcome: str,
    lifecycle_state: str,
) -> dict[str, Any]:
    if lifecycle_state not in {"running", "paused", "stopped", "archived"}:
        raise RunnerStateDurabilityError("command lifecycle state is invalid")
    observed_at = _utc_now()
    return {
        "kind": "RunnerDeploymentLifecycleFact.v1",
        "event_id": str(
            command_lifecycle_event_id(
                tenant_id=authority.tenant_id,
                trading_mode=authority.trading_mode,
                runner_id=authority.runner_id,
                deployment_instance_id=authority.deployment_instance_id,
                deployment_spec_id=authority.deployment_spec_id,
                deployment_spec_digest=authority.deployment_spec_digest,
                generation=authority.generation,
                lifecycle_state=lifecycle_state,
                command_fingerprint=command_fingerprint,
                outcome=outcome,
            )
        ),
        "occurred_at": observed_at,
        "tenant_id": authority.tenant_id,
        "mode": authority.trading_mode,
        "runner_id": str(authority.runner_id),
        "deployment_instance_id": str(authority.deployment_instance_id),
        "deployment_spec_id": str(authority.deployment_spec_id),
        "deployment_spec_digest": authority.deployment_spec_digest,
        "generation": authority.generation,
        "lifecycle_state": lifecycle_state,
        "command_fingerprint": command_fingerprint,
        "outcome": outcome,
        "observed_at": observed_at,
    }


def _state_digest(value: str, field: str) -> str:
    if not isinstance(value, str) or not _LOWER_HEX_64.fullmatch(value):
        raise RunnerStateDurabilityError(f"{field} must be lowercase SHA-256")
    return value


class RunnerFactJetStreamPublisher:
    """Drain a RunnerFactOutbox only after a JetStream PubAck."""

    def __init__(
        self,
        *,
        connection_profiles: Mapping[str, Any],
        outbox: RunnerFactOutbox,
        runner_id: UUID,
        authority_guard: Any,
        publish_timeout: float = 5.0,
    ) -> None:
        self._connection_profiles = dict(connection_profiles)
        if not self._connection_profiles or any(
            mode not in {"sandbox", "testnet", "live"} for mode in self._connection_profiles
        ):
            raise RunnerFactError("RunnerFact publisher transport modes are invalid")
        self._outbox = outbox
        self._runner_id = runner_id
        self._authority_guard = authority_guard
        self._publish_timeout = publish_timeout
        self._nats: dict[str, Any] = {}
        self._jetstreams: dict[str, Any] = {}

    async def connect(self, trading_mode: str) -> Any:
        profile = self._connection_profiles.get(trading_mode)
        if profile is None:
            raise RunnerFactError(
                f"RunnerFact mode {trading_mode!r} has no authenticated transport session"
            )
        profile.assert_active()
        connection = self._nats.get(trading_mode)
        if connection is not None and connection.is_connected:
            return self._jetstreams[trading_mode]
        if connection is not None and not connection.is_closed:
            raise RunnerFactError("RunnerFact transport is reconnecting")
        connection = await profile.connect(
            name=f"custos-runner-fact-{self._runner_id}-{trading_mode}",
            # nats-py treats both zero and negative limits as unbounded inside
            # its initial server selector. One permits a bounded retry.
            max_reconnect_attempts=1,
        )
        self._nats[trading_mode] = connection
        self._jetstreams[trading_mode] = connection.jetstream()
        return self._jetstreams[trading_mode]

    def is_mode_connected(self, trading_mode: str) -> bool:
        connection = self._nats.get(trading_mode)
        return bool(
            connection is not None
            and getattr(connection, "is_connected", False)
            and not getattr(connection, "is_closed", False)
        )

    async def drain_once(self) -> int:
        """Send every stream that the broker will take, once each per blocked peer.

        A stream that fails is set aside for the rest of the round and the next page
        is read without it, so a backlog larger than one page cannot hold the window
        against healthy streams. Order inside a stream is untouched: streams are set
        aside whole, never individual batches. The round ends because each page
        either retires a batch or adds a stream to the set aside, and both are finite.
        """
        self._authority_guard()
        delivered = 0
        facts_remaining, signals_remaining = await self._outbox.pending_counts()
        blocked_streams: set[str] = set()
        while facts_remaining > 0:
            batches = await self._outbox.pending(
                limit=min(64, facts_remaining), exclude_streams=blocked_streams
            )
            if not batches:
                break
            progressed = False
            for batch in batches:
                if batch.stream_key in blocked_streams:
                    continue
                facts_remaining -= 1
                try:
                    document = json.loads(batch.payload)
                    trading_mode = (
                        document.get("trading_mode") if isinstance(document, dict) else None
                    )
                    if trading_mode not in {"sandbox", "testnet", "live"}:
                        raise RunnerFactError("RunnerFact batch has no valid signed trading_mode")
                    profile = self._connection_profiles.get(trading_mode)
                    if profile is None:
                        raise RunnerFactError(
                            f"RunnerFact mode {trading_mode!r} has no authenticated transport session"
                        )
                    profile.assert_publish_subject(batch.subject)
                    jetstream = await self.connect(trading_mode)
                    ack = await jetstream.publish(
                        batch.subject,
                        batch.payload,
                        headers={"Nats-Msg-Id": str(batch.batch_id)},
                        timeout=self._publish_timeout,
                    )
                    broker_stream = getattr(ack, "stream", None)
                    broker_sequence = getattr(ack, "seq", None)
                    broker_domain = getattr(ack, "domain", None)
                    duplicate_value = getattr(ack, "duplicate", None)
                    if not isinstance(broker_stream, str) or not broker_stream:
                        raise RunnerFactError(
                            "JetStream publish returned no stream acknowledgement"
                        )
                    if type(broker_sequence) is not int or broker_sequence < 1:
                        raise RunnerFactError(
                            "JetStream publish returned no sequence acknowledgement"
                        )
                    if broker_domain is not None and not isinstance(broker_domain, str):
                        raise RunnerFactError("JetStream publish returned an invalid domain")
                    if duplicate_value is not None and not isinstance(duplicate_value, bool):
                        raise RunnerFactError(
                            "JetStream publish returned an invalid duplicate flag"
                        )
                    broker_domain = broker_domain or None
                    duplicate = bool(duplicate_value)
                except Exception as exc:
                    await self._outbox.record_failure(batch.batch_id, exc)
                    blocked_streams.add(batch.stream_key)
                    progressed = True
                    continue
                await self._outbox.commit_puback(
                    batch.batch_id,
                    broker_stream=broker_stream,
                    broker_sequence=broker_sequence,
                    broker_domain=broker_domain,
                    duplicate=duplicate,
                )
                delivered += 1
                progressed = True
            if not progressed:
                break
        blocked_signal_streams: set[str] = set()
        while signals_remaining > 0:
            signals = await self._outbox.pending_strategy_signals(
                limit=min(64, signals_remaining), exclude_streams=blocked_signal_streams
            )
            if not signals:
                break
            signal_progressed = False
            for signal in signals:
                if signal.stream_key in blocked_signal_streams:
                    continue
                signals_remaining -= 1
                try:
                    document = json.loads(signal.payload)
                    trading_mode = (
                        document.get("trading_mode") if isinstance(document, dict) else None
                    )
                    if trading_mode not in {"sandbox", "testnet", "live"}:
                        raise RunnerFactError("StrategySignal has no valid signed trading_mode")
                    profile = self._connection_profiles.get(trading_mode)
                    if profile is None:
                        raise RunnerFactError(
                            f"StrategySignal mode {trading_mode!r} has no authenticated transport session"
                        )
                    profile.assert_publish_subject(signal.subject)
                    jetstream = await self.connect(trading_mode)
                    ack = await jetstream.publish(
                        signal.subject,
                        signal.payload,
                        headers={"Nats-Msg-Id": str(signal.fact_id)},
                        timeout=self._publish_timeout,
                    )
                    broker_stream = getattr(ack, "stream", None)
                    broker_sequence = getattr(ack, "seq", None)
                    broker_domain = getattr(ack, "domain", None)
                    duplicate_value = getattr(ack, "duplicate", None)
                    if not isinstance(broker_stream, str) or not broker_stream:
                        raise RunnerFactError(
                            "JetStream publish returned no stream acknowledgement"
                        )
                    if type(broker_sequence) is not int or broker_sequence < 1:
                        raise RunnerFactError(
                            "JetStream publish returned no sequence acknowledgement"
                        )
                    if broker_domain is not None and not isinstance(broker_domain, str):
                        raise RunnerFactError("JetStream publish returned an invalid domain")
                    if duplicate_value is not None and not isinstance(duplicate_value, bool):
                        raise RunnerFactError(
                            "JetStream publish returned an invalid duplicate flag"
                        )
                    broker_domain = broker_domain or None
                    duplicate = bool(duplicate_value)
                except Exception as exc:
                    await self._outbox.record_strategy_signal_failure(signal.fact_id, exc)
                    blocked_signal_streams.add(signal.stream_key)
                    signal_progressed = True
                    continue
                await self._outbox.commit_strategy_signal_puback(
                    signal.fact_id,
                    broker_stream=broker_stream,
                    broker_sequence=broker_sequence,
                    broker_domain=broker_domain,
                    duplicate=duplicate,
                )
                delivered += 1
                signal_progressed = True
            if not signal_progressed:
                break
        return delivered

    async def run(self, stop: asyncio.Event, idle_seconds: float = 0.5) -> None:
        while not stop.is_set():
            try:
                delivered = await self.drain_once()
            except Exception as exc:  # broker/connect failures must never kill durable retry
                delivered = 0
                _log.error(
                    "runner_fact_publisher_failed",
                    error_type=type(exc).__name__,
                )
            if delivered == 0:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=idle_seconds)
                except TimeoutError:
                    pass

    async def close(self) -> None:
        connections = tuple(self._nats.values())
        self._nats.clear()
        self._jetstreams.clear()
        errors: list[Exception] = []
        for connection in connections:
            try:
                if connection.is_connected:
                    try:
                        await connection.drain()
                    except Exception as exc:
                        _log.warning(
                            "runner_fact_transport_drain_failed", error_type=type(exc).__name__
                        )
            finally:
                if not connection.is_closed:
                    try:
                        await connection.close()
                    except Exception as exc:
                        errors.append(exc)
        if errors:
            raise ExceptionGroup("RunnerFact transport close failures", errors)


class RunnerFactEmitter:
    """Small engine-facing facade; all durable mechanics stay behind it."""

    def __init__(
        self,
        outbox: RunnerFactOutbox,
        identity: RunnerFactIdentity,
        authority_guard: Any,
    ) -> None:
        self._outbox = outbox
        self._identity = identity
        self._authority_guard = authority_guard

    def remember_order(
        self,
        *,
        deployment_instance_id: str,
        client_order_id: str,
        direction: str,
        order_role: str,
    ) -> None:
        self._outbox.remember_order_sync(
            deployment_instance_id=deployment_instance_id,
            client_order_id=client_order_id,
            direction=direction,
            order_role=order_role,
        )

    def current_position_fills(self, authority: RunnerFactAuthority) -> list[dict[str, str]]:
        with self._outbox.scoped_connection(instance=str(authority.deployment_instance_id)) as conn:
            # One read snapshot even if other observations arrive between history pages.
            if not conn.in_transaction:
                conn.execute("BEGIN")
            return current_position_fills(conn, authority)

    def recall_orders(self, deployment_instance_id: str) -> dict[str, tuple[str, str]]:
        return self._outbox.recall_orders_sync(deployment_instance_id)

    def forget_order(self, *, deployment_instance_id: str, client_order_id: str) -> None:
        self._outbox.forget_order_sync(
            deployment_instance_id=deployment_instance_id,
            client_order_id=client_order_id,
        )

    def release_order(
        self, *, deployment_instance_id: str, client_order_id: str, released_at_ns: int
    ) -> None:
        self._outbox.release_order_sync(
            deployment_instance_id=deployment_instance_id,
            client_order_id=client_order_id,
            released_at_ns=released_at_ns,
        )

    def prune_released_orders(
        self, *, deployment_instance_id: str, released_before_ns: int
    ) -> tuple[str, ...]:
        return self._outbox.prune_released_orders_sync(
            deployment_instance_id=deployment_instance_id,
            released_before_ns=released_before_ns,
        )

    def awaits_start(self, authority: RunnerFactAuthority) -> bool:
        """This instance's start is not recorded yet, so its facts are still held."""

        return self._outbox.holds_start_facts(authority)

    async def emit(
        self,
        authority: RunnerFactAuthority,
        facts: Iterable[Mapping[str, Any]],
    ) -> UUID | None:
        self._authority_guard()
        return await self._outbox.enqueue(authority, self._identity, tuple(facts))

    async def emit_observability(
        self,
        authority: RunnerFactAuthority,
        facts: ObservabilityFactPlan,
        command_fingerprint: str,
        opening_owner=None,
    ) -> UUID | None:
        self._authority_guard()
        return await self._outbox.enqueue_observability(
            authority, self._identity, facts, command_fingerprint, opening_owner
        )

    async def emit_ledger_group(
        self,
        authority: RunnerFactAuthority,
        capture: FrozenLedgerCapture,
        record: GroupRecord | None = None,
    ) -> tuple[UUID, ...]:
        self._authority_guard()
        return await self._outbox.enqueue_ledger_group(authority, self._identity, capture, record)

    async def emit_group(
        self,
        authority: RunnerFactAuthority,
        batches: Sequence[Sequence[Mapping[str, Any]]],
        record: GroupRecord | None = None,
    ) -> tuple[UUID, ...]:
        self._authority_guard()
        return await self._outbox.enqueue_group(authority, self._identity, batches, record)

    def check_replayed_facts_sync(
        self, authority: RunnerFactAuthority, facts: Sequence[Mapping[str, Any]]
    ) -> None:
        self._authority_guard()
        self._outbox.check_replayed_facts_sync(authority, facts)

    def emit_sync(
        self,
        authority: RunnerFactAuthority,
        facts: Iterable[Mapping[str, Any]],
    ) -> UUID | None:
        self._authority_guard()
        return self._outbox.enqueue_sync(authority, self._identity, tuple(facts))

    async def owe_month_close(
        self,
        authority: RunnerFactAuthority,
        period: str,
        closed_at: datetime | str,
    ) -> None:
        await self._outbox.owe_month_close(authority, period, closed_at)

    def emit_strategy_signal_sync(
        self,
        authority: RunnerFactAuthority,
        *,
        fact_id: UUID | str,
        instrument: str,
        timeframe: str,
        direction: Literal["long", "short", "flat"],
        occurred_at: datetime | str,
        input_digest: str,
        strategy_version: str,
        trace_id: UUID | str,
        client_order_id: str | None = None,
    ) -> UUID | None:
        self._authority_guard()
        return self._outbox.enqueue_strategy_signal_sync(
            authority,
            self._identity,
            fact_id=fact_id,
            instrument=instrument,
            timeframe=timeframe,
            direction=direction,
            occurred_at=occurred_at,
            input_digest=input_digest,
            strategy_version=strategy_version,
            trace_id=trace_id,
            client_order_id=client_order_id,
        )


def runner_instance_projectors(trading_mode: str) -> tuple[str, ...]:
    """Every projector one deployment instance must have bound before this runner
    may start it or sign anything for it.

    The lifecycle projector signs the instance's command outcomes, including a
    refusal; the others sign what a running instance produces. A real venue adds
    independent reconciliation.
    """

    projectors = ["deployment_lifecycle", "settlement", "risk", "health"]
    if trading_mode in {"testnet", "live"}:
        projectors.append("reconciliation")
    return tuple(projectors)


class _InstanceScopeAuthority(Protocol):
    def require_scope_bindings(
        self,
        *,
        projectors: Iterable[str],
        trading_mode: str,
        deployment_instance_id: UUID | str,
        deployment_spec_id: UUID | str,
        deployment_spec_digest: str,
        strategy_id: UUID | str,
    ) -> None: ...


def runner_instance_binding_gap(
    capability: _InstanceScopeAuthority,
    *,
    trading_mode: str,
    deployment_instance_id: UUID | str,
    deployment_spec_id: UUID | str,
    deployment_spec_digest: str,
    strategy_id: UUID | str,
) -> str | None:
    """Why the runner's capability cannot yet sign for this instance, or None.

    This is the one criterion for both a fresh command and a startup recovery.
    The capability is loaded once at startup, so an instance that is not bound
    now was never started by this process; it stays unbound until the runner
    restarts with a capability that binds it.
    """

    try:
        capability.require_scope_bindings(
            projectors=runner_instance_projectors(trading_mode),
            trading_mode=trading_mode,
            deployment_instance_id=deployment_instance_id,
            deployment_spec_id=deployment_spec_id,
            deployment_spec_digest=deployment_spec_digest,
            strategy_id=strategy_id,
        )
    except RunnerFactContractError as error:
        return str(error)
    return None


def runner_command_binding_gap(
    capability: _InstanceScopeAuthority,
    verified: VerifiedRunnerCommand,
) -> str | None:
    """``runner_instance_binding_gap`` for the instance a verified command addresses."""

    command = verified.command
    return runner_instance_binding_gap(
        capability,
        trading_mode=command.trading_mode,
        deployment_instance_id=command.deployment_instance_id,
        deployment_spec_id=command.deployment_spec_id,
        deployment_spec_digest=command.deployment_spec_digest,
        strategy_id=command.strategy_id,
    )


@dataclass(frozen=True, slots=True)
class RunnerCapabilityScopeBinding:
    projector: str
    trading_mode: str
    deployment_instance_id: str
    deployment_spec_id: str
    deployment_spec_digest: str
    strategy_id: str
    source_policy_digest: str | None
    required_venues: tuple[tuple[str, str], ...]

    def evidence_value(self) -> dict[str, Any]:
        return {
            "projector": self.projector,
            "trading_mode": self.trading_mode,
            "deployment_instance_id": self.deployment_instance_id,
            "deployment_spec_id": self.deployment_spec_id,
            "deployment_spec_digest": self.deployment_spec_digest,
            "strategy_id": self.strategy_id,
            "source_policy_digest": self.source_policy_digest,
            "required_venues": [
                {"venue": venue, "ledger_source": ledger_source}
                for venue, ledger_source in self.required_venues
            ],
        }


def _canonical_uuid_value(value: object, field: str) -> str:
    try:
        parsed = UUID(str(value))
    except (TypeError, ValueError, AttributeError) as exc:
        raise RunnerFactContractError(f"{field} must be a UUID") from exc
    if parsed.int == 0:
        raise RunnerFactContractError(f"{field} must not be nil")
    return str(parsed)


def normalize_capability_scope_bindings(
    manifest: Mapping[str, Any],
) -> tuple[RunnerCapabilityScopeBinding, ...]:
    """Reproduce Crucible's declared_bindings order and normalized JSON shape."""

    base_fields = {
        "trading_mode",
        "deployment_instance_id",
        "deployment_spec_id",
        "deployment_spec_digest",
        "strategy_id",
    }
    declarations: tuple[tuple[str, str, set[str]], ...] = (
        ("settlement", "settlement_scope_bindings", set()),
        ("risk", "risk_scope_bindings", {"resource_type", "resource_id"}),
        (
            "reconciliation",
            "reconciliation_scope_bindings",
            {"source_policy_digest", "required_venues"},
        ),
        (
            "health",
            "health_scope_bindings",
            {"expected_cadence_seconds", "grace_seconds"},
        ),
        ("deployment_lifecycle", "deployment_lifecycle_scope_bindings", set()),
    )
    result: list[RunnerCapabilityScopeBinding] = []
    identities: set[tuple[str, str]] = set()
    for projector, field, extra_fields in declarations:
        rows = manifest.get(field, [])
        if not isinstance(rows, list):
            raise RunnerFactContractError(f"{field} must be a list")
        for index, raw in enumerate(rows):
            label = f"{field}[{index}]"
            if not isinstance(raw, dict) or set(raw) != base_fields | extra_fields:
                raise RunnerFactContractError(f"{label} has an invalid field set")
            mode = raw["trading_mode"]
            if mode not in {"live", "sandbox", "testnet"}:
                raise RunnerFactContractError(f"{label}.trading_mode is invalid")
            instance_id = _canonical_uuid_value(
                raw["deployment_instance_id"], f"{label}.deployment_instance_id"
            )
            spec_id = _canonical_uuid_value(
                raw["deployment_spec_id"], f"{label}.deployment_spec_id"
            )
            strategy_id = _canonical_uuid_value(raw["strategy_id"], f"{label}.strategy_id")
            spec_digest = raw["deployment_spec_digest"]
            if not _is_lower_sha256(spec_digest):
                raise RunnerFactContractError(
                    f"{label}.deployment_spec_digest must be lowercase SHA-256"
                )
            identity = (projector, instance_id)
            if identity in identities:
                raise RunnerFactContractError(
                    f"{projector} repeats deployment_instance_id {instance_id}"
                )
            identities.add(identity)

            source_policy_digest: str | None = None
            required_venues: tuple[tuple[str, str], ...] = ()
            if projector == "risk":
                _non_empty(raw["resource_type"], f"{label}.resource_type")
                _canonical_uuid_value(raw["resource_id"], f"{label}.resource_id")
            elif projector == "reconciliation":
                source_policy_digest = raw["source_policy_digest"]
                if not _is_lower_sha256(source_policy_digest):
                    raise RunnerFactContractError(
                        f"{label}.source_policy_digest must be lowercase SHA-256"
                    )
                venues = raw["required_venues"]
                if not isinstance(venues, list) or not venues:
                    raise RunnerFactContractError(f"{label}.required_venues must be non-empty")
                normalized_venues: list[tuple[str, str]] = []
                for venue_index, venue_source in enumerate(venues):
                    venue_label = f"{label}.required_venues[{venue_index}]"
                    if not isinstance(venue_source, dict) or set(venue_source) != {
                        "venue",
                        "ledger_source",
                    }:
                        raise RunnerFactContractError(f"{venue_label} has an invalid field set")
                    venue = _non_empty(venue_source["venue"], f"{venue_label}.venue")
                    ledger_source = venue_source["ledger_source"]
                    if ledger_source not in {"venue_api", "drop_copy"}:
                        raise RunnerFactContractError(
                            f"{venue_label}.ledger_source is not independently authoritative"
                        )
                    normalized_venues.append((venue, ledger_source))
                if len(normalized_venues) != len(set(normalized_venues)):
                    raise RunnerFactContractError(f"{label}.required_venues contains duplicates")
                required_venues = tuple(normalized_venues)
            elif projector == "health":
                cadence = raw["expected_cadence_seconds"]
                grace = raw["grace_seconds"]
                if type(cadence) is not int or cadence <= 0 or type(grace) is not int or grace < 0:
                    raise RunnerFactContractError(f"{label} cadence/grace values are invalid")

            result.append(
                RunnerCapabilityScopeBinding(
                    projector=projector,
                    trading_mode=mode,
                    deployment_instance_id=instance_id,
                    deployment_spec_id=spec_id,
                    deployment_spec_digest=spec_digest,
                    strategy_id=strategy_id,
                    source_policy_digest=source_policy_digest,
                    required_venues=required_venues,
                )
            )
    return tuple(result)


def capability_scope_binding_values(
    bindings: Iterable[RunnerCapabilityScopeBinding],
) -> list[dict[str, Any]]:
    return [binding.evidence_value() for binding in bindings]


def capability_binding_evidence_digest(
    tenant_id: str,
    runner_id: UUID | str,
    bindings: Iterable[RunnerCapabilityScopeBinding],
) -> str:
    evidence = {
        "schema_version": 1,
        "tenant_id": _non_empty(tenant_id, "tenant_id"),
        "runner_id": _canonical_uuid_value(runner_id, "runner_id"),
        "bindings": capability_scope_binding_values(bindings),
    }
    return _sha256_hex(_canonical_json_bytes(evidence))


@dataclass(frozen=True, slots=True)
class RunnerCapabilityReceipt:
    """Public, non-secret authority returned by atomic Runner publication."""

    tenant_id: str
    runner_id: UUID
    capability_version_id: UUID
    capability_version: int
    manifest_digest: str
    key_id: str
    key_version: int
    algorithm: str
    public_key_digest: str
    binding_status: str
    binding_evidence_digest: str
    capability_manifest: Mapping[str, Any]
    scope_bindings: tuple[RunnerCapabilityScopeBinding, ...]
    valid_from: str | None = None

    def require_scope_bindings(
        self,
        *,
        projectors: Iterable[str],
        trading_mode: str,
        deployment_instance_id: UUID | str,
        deployment_spec_id: UUID | str,
        deployment_spec_digest: str,
        strategy_id: UUID | str,
    ) -> None:
        instance_id = _canonical_uuid_value(deployment_instance_id, "deployment_instance_id")
        spec_id = _canonical_uuid_value(deployment_spec_id, "deployment_spec_id")
        strategy = _canonical_uuid_value(strategy_id, "strategy_id")
        if trading_mode not in {"live", "sandbox", "testnet"} or not _is_lower_sha256(
            deployment_spec_digest
        ):
            raise RunnerFactContractError("runtime DeploymentInstance scope is invalid")
        required = tuple(projectors)
        if not required or len(required) != len(set(required)):
            raise RunnerFactContractError("required projector set is empty or duplicated")
        for projector in required:
            candidates = [
                binding
                for binding in self.scope_bindings
                if binding.projector == projector and binding.deployment_instance_id == instance_id
            ]
            if len(candidates) != 1:
                raise RunnerFactContractError(
                    f"capability has no unique {projector} binding for DeploymentInstance"
                )
            binding = candidates[0]
            if (
                binding.trading_mode != trading_mode
                or binding.deployment_spec_id != spec_id
                or binding.deployment_spec_digest != deployment_spec_digest
                or binding.strategy_id != strategy
            ):
                raise RunnerFactContractError(
                    f"capability {projector} binding does not match runtime DeploymentInstance"
                )

    @classmethod
    def load(cls, path: str | os.PathLike[str]) -> RunnerCapabilityReceipt:
        from pathlib import Path

        try:
            document = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RunnerFactContractError("Runner capability receipt is unreadable") from exc
        return cls.from_document(document)

    @classmethod
    def from_document(cls, document: object) -> RunnerCapabilityReceipt:
        if not isinstance(document, dict):
            raise RunnerFactContractError("Runner capability receipt must be a JSON object")
        required = {
            "tenant_id",
            "schema_version",
            "runner_id",
            "capability_version_id",
            "capability_version",
            "manifest_digest",
            "key_id",
            "key_version",
            "algorithm",
            "public_key_digest",
            "binding_status",
            "binding_evidence_digest",
            "capability_manifest",
            "scope_bindings",
        }
        if not required.issubset(document):
            raise RunnerFactContractError("Runner capability receipt is incomplete")
        manifest_digest = document["manifest_digest"]
        public_key_digest = document["public_key_digest"]
        binding_status = document["binding_status"]
        evidence_digest = document.get("binding_evidence_digest")
        manifest = document["capability_manifest"]
        if not isinstance(manifest, dict):
            raise RunnerFactContractError("receipt capability_manifest must be an object")
        declared_contract = (
            manifest.get("fact_kind_projectors"),
            manifest.get("runner_fact_contracts"),
        )
        known_contract = (
            declared_contract in RUNNER_FACT_CAPABILITY_SHAPES
            or _known_qualified_opening_contract(manifest)
        )
        if (
            manifest.get("closed_fact_union") is not True
            or not known_contract
            or manifest.get("unknown_fact_kind") != "terminal_unsupported_contract"
        ):
            raise RunnerFactContractError(
                "receipt capability_manifest differs from the closed fact projector contract"
            )
        if "runtime" not in manifest:
            raise RunnerFactContractError(
                "runtime_identity_missing: receipt capability_manifest declares no runtime; "
                "publish the capability again with this runtime, then restart the runner"
            )
        try:
            validate_runtime_identity(manifest["runtime"])
        except RuntimeIdentityError as exc:
            raise RunnerFactContractError(f"receipt capability_manifest {exc}") from exc
        bindings = normalize_capability_scope_bindings(manifest)
        binding_values = capability_scope_binding_values(bindings)
        if (
            document["schema_version"] != 1
            or not _is_lower_sha256(manifest_digest)
            or not _is_lower_sha256(public_key_digest)
            or binding_status != "validated"
            or not _is_lower_sha256(evidence_digest)
            or document["algorithm"] != "ed25519"
            or type(document["capability_version"]) is not int
            or document["capability_version"] < 1
            or type(document["key_version"]) is not int
            or document["key_version"] != 1
        ):
            raise RunnerFactContractError(
                "Runner capability receipt violates the v1 authority contract"
            )
        if _sha256_hex(_canonical_json_bytes(manifest)) != manifest_digest:
            raise RunnerFactContractError("receipt capability_manifest digest mismatch")
        if document["scope_bindings"] != binding_values:
            raise RunnerFactContractError("receipt normalized scope_bindings mismatch")
        calculated_evidence_digest = capability_binding_evidence_digest(
            document["tenant_id"], document["runner_id"], bindings
        )
        if calculated_evidence_digest != evidence_digest:
            raise RunnerFactContractError("receipt binding evidence digest mismatch")
        try:
            return cls(
                tenant_id=_non_empty(document["tenant_id"], "tenant_id"),
                runner_id=UUID(str(document["runner_id"])),
                capability_version_id=UUID(str(document["capability_version_id"])),
                capability_version=document["capability_version"],
                manifest_digest=manifest_digest,
                key_id=_non_empty(document["key_id"], "key_id"),
                key_version=document["key_version"],
                algorithm=document["algorithm"],
                public_key_digest=public_key_digest,
                binding_status=binding_status,
                binding_evidence_digest=evidence_digest,
                capability_manifest=manifest,
                scope_bindings=bindings,
                valid_from=(
                    normalize_utc_timestamp(document["valid_from"])
                    if "valid_from" in document
                    else None
                ),
            )
        except (TypeError, ValueError, AttributeError, OverflowError) as exc:
            raise RunnerFactContractError("Runner capability receipt identity is invalid") from exc


def _is_lower_sha256(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )
