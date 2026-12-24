#!/usr/bin/env python3
"""Generate the conformance vectors consumers of Custos contracts execute.

Each vector carries the exact bytes of one message as a JSON string, so a
consumer can test its own parser and digests against them. Vectors marked
``producer-canonical`` are rendered here by the runner's production code from the
semantic ``producer_input`` they record; ``tolerance`` vectors carry spellings the
runner does not write but a consumer must handle as the expectation says.

``--check`` regenerates every vector file and compares bytes.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import Any
from unittest import mock
from uuid import UUID

from custos_toolkit.contracts.strategy_execution import canonical_json_bytes

from custos.core import runner_deployment_lifecycle_fact as lifecycle_module
from custos.core import runtime_log_fact as runtime_log_module
from custos.core.opening_inventory_contract import (
    BINANCE_ACCOUNT_UID_MAX,
    BINANCE_CAPTURE_API,
    BINANCE_CAPTURE_MODEL,
    BINANCE_CASH_MAPPING,
    BINANCE_READ_WINDOW_MAX_MS,
    MAX_INVENTORY_ROWS,
    NATIVE_CAPTURE_CHANNELS,
    PAPERTRADE_CAPTURE_API,
    PAPERTRADE_CAPTURE_MODEL,
    native_capture_token,
    papertrade_cash_inventory,
    unavailable_opening_inventory,
)
from custos.core.runner_deployment_lifecycle_fact import RunnerDeploymentLifecycleFact
from custos.core.runner_fact import (
    ORDER_EVENT_FIELDS,
    ORDER_EVENTS,
    ORDER_PRICE_RULES,
    RUNNER_FACT_CAPABILITY_SHAPES,
    RUNNER_FACT_SCHEMA_VERSION,
    RunnerFactAuthority,
    RunnerFactIdentity,
    equity_snapshot,
    execution_fill,
    fill_correction_fact,
    order_event_fact,
    position_closed,
    position_snapshot,
    runner_fact_capability_shape,
    runner_fact_signing_header,
    runner_fact_signing_preimage,
    settlement_fee,
    settlement_fill,
)
from custos.core.runner_fact_producer import RunnerFactDeployment, RunnerFactEventBridge
from custos.core.runtime_authority import PAPERTRADE_CHAIN_ID, PAPERTRADE_EXCHANGE
from custos.core.runtime_log_fact import RunnerRuntimeLogEmitter, RuntimeLogRedactor
from custos.core.utc_time import render_utc_nanos

ROOT = Path(__file__).resolve().parents[1]
RUNNER_FACT_VECTORS_PATH = Path("docs/authority/conformance/runner-fact-batch-v1.vectors.json")
RUNNER_FACT_SEQUENCES_PATH = Path("docs/authority/conformance/runner-fact-batch-v1.sequences.json")
LINEAGE_GOLDEN_PATH = Path("docs/authority/runner-fact-lineage-golden-v1.json")
STRATEGY_VECTORS_PATH = Path("docs/authority/conformance/strategy-canonical-json-v1.vectors.json")
RUNNER_FACT_CONTRACT = ("alephain.custos.runner_fact_batch.v1", 11)
STRATEGY_CANONICAL_CONTRACT = ("alephain.custos.strategy_canonical_json.v1", 1)
CAPABILITY_MANIFEST_PATH = Path("docs/authority/runner-fact-capability-manifest-v1.json")

# What each refusal means, and where in the consumer it is decided. A class is a
# kind of wrongness; a stage is the earliest point that has what it takes to see it.
ERROR_CLASS_DEFINITIONS = {
    "unknown_field": "a member the published schema does not name for its object",
    "non_canonical_decimal": (
        "a decimal string in any spelling other than its one canonical form: no exponent, "
        "no leading zero before other digits, no trailing fractional zero, no negative zero"
    ),
    "binary_float": "a JSON number where the contract carries a decimal string",
    "missing_timezone": "a timestamp without its UTC designator",
    "digest_mismatch": "a payload or envelope digest that does not match the bytes it covers",
    "identity_conflict": (
        "an identifier already bound to a different fact, such as one position_id under two "
        "different closes"
    ),
    "schema_violation": (
        "a message the published schema refuses: a missing or forbidden member, a wrong "
        "type, a value outside its enum or pattern, a bound"
    ),
    "decimal_out_of_range": (
        "a decimal the consumer cannot hold: a scale above 28 or a mantissa above 2**96 - 1"
    ),
    "invariant_violation": (
        "a single fact the schema admits but a rule across its own fields refuses, such as a "
        "commission reversal larger than the commission it reverses; the fact alone decides it"
    ),
    "unknown_reference": (
        "a fact naming another fact the consumer never received, such as a fill correction "
        "for a fill that was never signed"
    ),
    "capability_mismatch": "a fact of a kind the runner's capability record does not declare",
}
ERROR_CLASSES = tuple(ERROR_CLASS_DEFINITIONS)
STAGES = {
    "decode": (
        "refused from the batch bytes alone, while parsing the envelope and each fact, "
        "before any state changes"
    ),
    "admission": (
        "refused after decode and before the inbox takes the batch, by a check that needs "
        "the capability record the batch's capability_manifest_digest names; no state changes"
    ),
    "projection": (
        "taken into the inbox, then refused by a projector because of state the batch "
        "does not carry"
    ),
}
# A test-only signing seed; it signs nothing outside these vectors.
TEST_SIGNING_SEED = bytes(range(1, 33))
TENANT_ID = "acme"
TRADING_MODE = "sandbox"
RUNNER_ID = UUID("10000000-0000-4000-8000-000000000001")
INSTANCE_ID = UUID("20000000-0000-4000-8000-000000000002")
SPEC_ID = UUID("30000000-0000-4000-8000-000000000003")
STRATEGY_ID = UUID("40000000-0000-4000-8000-000000000004")
CAPABILITY_ID = UUID("50000000-0000-4000-8000-000000000005")
SPEC_DIGEST = "a" * 64
GENERATION = 7
COMMAND_FINGERPRINT = "e" * 64
CORRELATION_ID = UUID("70000000-0000-4000-8000-000000000007")
BATCH_NAMESPACE = "custos.conformance.batch"

WHOLE_SECOND_NS = 1_791_075_723_000_000_000
MILLISECOND_NS = 1_791_075_723_632_000_000
MICROSECOND_NS = 1_791_075_723_632_001_000
NANOSECOND_NS = 1_791_075_723_632_001_001


def _canonical(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _pretty(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _sidecar(path: Path, payload: bytes) -> bytes:
    return f"{_sha256(payload)}  {path.name}\n".encode("ascii")


def identity() -> RunnerFactIdentity:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    public = (
        Ed25519PrivateKey.from_private_bytes(TEST_SIGNING_SEED)
        .public_key()
        .public_bytes(encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw)
    )
    return RunnerFactIdentity.from_private_bytes(
        TEST_SIGNING_SEED, f"ed25519-{_sha256(public)[:32]}"
    )


def authority() -> RunnerFactAuthority:
    manifest = json.loads((ROOT / CAPABILITY_MANIFEST_PATH).read_text(encoding="utf-8"))
    return RunnerFactAuthority(
        tenant_id=TENANT_ID,
        trading_mode=TRADING_MODE,
        runner_id=RUNNER_ID,
        deployment_instance_id=INSTANCE_ID,
        deployment_spec_id=SPEC_ID,
        deployment_spec_digest=SPEC_DIGEST,
        generation=GENERATION,
        strategy_id=STRATEGY_ID,
        capability_version_id=CAPABILITY_ID,
        capability_version=1,
        capability_manifest_digest=_sha256(_canonical(manifest)),
    )


def lineage_authority() -> RunnerFactAuthority:
    """The stream of the lineage golden: a capability that declares order lineage
    and fill correction, so its batches may carry the two kinds."""

    golden = json.loads((ROOT / LINEAGE_GOLDEN_PATH).read_text(encoding="utf-8"))
    batch = golden["batches"][0]
    return RunnerFactAuthority(
        tenant_id=batch["tenant_id"],
        trading_mode=batch["trading_mode"],
        runner_id=UUID(batch["runner_id"]),
        deployment_instance_id=UUID(batch["deployment_instance_id"]),
        deployment_spec_id=UUID(batch["deployment_spec_id"]),
        deployment_spec_digest=batch["deployment_spec_digest"],
        generation=batch["generation"],
        strategy_id=UUID(batch["strategy_id"]),
        capability_version_id=UUID(batch["capability_version_id"]),
        capability_version=batch["capability_version"],
        capability_manifest_digest=batch["capability_manifest_digest"],
    )


@contextmanager
def clock_ns(epoch_ns: int) -> Iterator[None]:
    """Hold the runner's nanosecond clock still while a fact reads it."""

    with (
        mock.patch.object(lifecycle_module.time, "time_ns", return_value=epoch_ns),
        mock.patch.object(runtime_log_module.time, "time_ns", return_value=epoch_ns),
    ):
        yield


def lifecycle_fact(epoch_ns: int) -> dict[str, Any]:
    with clock_ns(epoch_ns):
        fact = RunnerDeploymentLifecycleFact.observed(
            authority(),
            generation=GENERATION,
            lifecycle_state="running",
            command_fingerprint=COMMAND_FINGERPRINT,
            outcome="applied",
        )
    return fact.to_wire()


def runtime_log_fact(epoch_ns: int, message: str = "strategy started") -> dict[str, Any]:
    emitter = object.__new__(RunnerRuntimeLogEmitter)
    emitter._redactor = RuntimeLogRedactor()
    with clock_ns(epoch_ns):
        return emitter.compose(
            authority(),
            level="INFO",
            component="engine",
            message=message,
            structured_fields={"phase": "start"},
            correlation_id=CORRELATION_ID,
            causation_id=None,
        )


class _CapturingEmitter:
    def __init__(self) -> None:
        self.facts: list[dict[str, Any]] = []

    def emit_sync(self, _authority: RunnerFactAuthority, facts: Sequence[Mapping[str, Any]]):
        self.facts.extend(dict(fact) for fact in facts)
        return tuple(facts)


class PositionClosed:
    """The PositionClosed fields the runner's event bridge reads."""

    def __init__(self, fields: Mapping[str, Any]) -> None:
        for name, value in fields.items():
            setattr(self, name, value)


def bridged_position_closes(events: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Turn engine PositionClosed events into facts through the production bridge."""

    capture = _CapturingEmitter()
    deployment = RunnerFactDeployment(
        authority=authority(),
        deployment_instance_id=str(INSTANCE_ID),
        deployment_spec_id=str(SPEC_ID),
        deployment_spec_digest=SPEC_DIGEST,
        venue="BINANCE",
        connector="binance_perpetual",
        currency="USDT",
        reconciliation_available=True,
        strategy_version="v1",
        timeframe="1-MINUTE",
    )
    bridge = RunnerFactEventBridge(emitter=capture, deployment=deployment)
    for event in events:
        bridge._on_position_event(PositionClosed(event))
    return capture.facts


def _batch_id(vector_id: str, source_seq_start: int) -> str:
    return str(
        UUID(
            bytes=hashlib.sha256(
                f"{BATCH_NAMESPACE}\0{vector_id}\0{source_seq_start}".encode()
            ).digest()[:16],
            version=4,
        )
    )


def signed_batch(
    vector_id: str,
    facts: Sequence[Mapping[str, Any]],
    *,
    emitted_at: str,
    source_seq_start: int = 1,
    auth: RunnerFactAuthority | None = None,
) -> dict[str, Any]:
    """Sequence, digest and sign facts the way the runner's outbox does."""

    sequenced = [{**fact, "seq": source_seq_start + offset} for offset, fact in enumerate(facts)]
    auth = auth or authority()
    signer = identity()
    header = {
        "schema_version": RUNNER_FACT_SCHEMA_VERSION,
        "batch_id": _batch_id(vector_id, source_seq_start),
        "tenant_id": auth.tenant_id,
        "trading_mode": auth.trading_mode,
        "runner_id": str(auth.runner_id),
        "deployment_instance_id": str(auth.deployment_instance_id),
        "deployment_spec_id": str(auth.deployment_spec_id),
        "deployment_spec_digest": auth.deployment_spec_digest,
        "generation": auth.generation,
        "strategy_id": str(auth.strategy_id),
        "capability_version_id": str(auth.capability_version_id),
        "capability_version": auth.capability_version,
        "capability_manifest_digest": auth.capability_manifest_digest,
        "key_id": signer.key_id,
        "emitted_at": emitted_at,
        "source_seq_start": source_seq_start,
        "source_seq_end": source_seq_start + len(sequenced) - 1,
        "payload_digest": _sha256(_canonical(sequenced)),
    }
    header = runner_fact_signing_header(header)
    return {
        **header,
        "facts": sequenced,
        "signature": signer.sign_batch_payload(_canonical(header)),
    }


def raw(batch: Mapping[str, Any]) -> str:
    """The batch exactly as the outbox publishes it."""

    return _canonical(batch).decode("utf-8")


def accept(batch: Mapping[str, Any], *, typed_roundtrip_equal: bool) -> dict[str, Any]:
    preimage = runner_fact_signing_preimage(batch)
    return {
        "outcome": "accept",
        "payload_digest": _sha256(_canonical(batch["facts"])),
        "envelope_digest": _sha256(_canonical(batch)),
        "signing_preimage_hex": preimage.hex(),
        "typed_roundtrip_equal": typed_roundtrip_equal,
    }


def reject(error_class: str, stage: str) -> dict[str, Any]:
    if error_class not in ERROR_CLASSES or stage not in STAGES:
        raise ValueError(f"no error class {error_class} at stage {stage}")
    return {"outcome": "reject", "error_class": error_class, "stage": stage}


# A vector refused at decode that the published schema still admits says so: the
# schema states some bounds only approximately (maxLength counts characters where
# the consumer counts UTF-8 bytes, and a pattern cannot compare a mantissa with
# 2**96 - 1) and states no rule across the fields of a fact.
SCHEMA_COARSE = {"schema_outcome": "accept"}
SCHEMA_OUTCOME = (
    "present only on a vector refused at decode that the published schema admits: the "
    "schema states some bounds only approximately (maxLength counts characters where the "
    "consumer counts UTF-8 bytes, and a pattern cannot compare a mantissa with 2**96 - 1) "
    "and states no rule across the fields of a fact (invariant_violation). Every other "
    "vector refused at decode is refused by the schema too; vectors refused at admission "
    "or projection, and accepted vectors, pass it"
)


def _closed(position_id: str, realized_pnl: Any, event_id: str) -> dict[str, Any]:
    fact = position_closed(
        event_id=UUID(event_id),
        position_id=UUID(position_id),
        realized_pnl="1",
        currency="USDT",
        opened_at="2026-08-06T07:00:00Z",
        closed_at="2026-08-06T07:01:00Z",
    )
    fact["realized_pnl"] = realized_pnl
    return fact


UTC_INSTANTS = (
    ("utc-whole-second", WHOLE_SECOND_NS, "2026-10-04T01:02:03Z"),
    ("utc-millisecond-instant", MILLISECOND_NS, "2026-10-04T01:02:03.632Z"),
    ("utc-microsecond-instant", MICROSECOND_NS, "2026-10-04T01:02:03.632001Z"),
    ("utc-nanosecond-instant", NANOSECOND_NS, "2026-10-04T01:02:03.632001001Z"),
)
NETTING_EVENTS = (
    {
        "event_id": "E-1",
        "position_id": "BTCUSDT-PERP.BINANCE-NETTING",
        "opening_order_id": "O-1",
        "realized_pnl": "10 USDT",
        "currency": "USDT",
        "ts_opened": 1_791_075_600_000_000_000,
        "ts_closed": 1_791_075_660_000_000_000,
    },
    {
        "event_id": "E-2",
        "position_id": "BTCUSDT-PERP.BINANCE-NETTING",
        "opening_order_id": "O-2",
        "realized_pnl": "-4.25 USDT",
        "currency": "USDT",
        "ts_opened": 1_791_075_720_000_000_000,
        "ts_closed": 1_791_075_780_000_000_000,
    },
)
STRING_ESCAPES = 'ord-\u0001\t"\\é😀'
FILL_EVENT = "92000000-0000-4000-8000-000000000005"
# venue_trade_id, bounded at 256 UTF-8 bytes; U+00E9 is two bytes, so 128 of them
# sit exactly at the bound with half as many characters. Control characters sit
# inside the value: the runner trims surrounding whitespace, and U+0085 is both a
# control character and whitespace.
IDENTIFIER_VECTORS: tuple[tuple[str, str, str, dict[str, Any] | None], ...] = (
    ("identifier-at-byte-limit", "é" * 128, "accept", None),
    ("identifier-over-byte-limit", "é" * 128 + "a", "reject", SCHEMA_COARSE),
    ("identifier-over-character-limit", "a" * 257, "reject", None),
    ("identifier-c0-control", "T-\u0001-1", "reject", None),
    ("identifier-delete", "T-\u007f-1", "reject", None),
    ("identifier-c1-control", "T-\u0085-1", "reject", None),
)
# Spellings the runner never writes, each tried in a decimal field of every
# consumer decoding style: a plain field of an execution fill, a top-level
# equity amount and a row inside a position snapshot.
DECIMAL_SPELLINGS: tuple[tuple[str, Any, str], ...] = (
    ("trailing-zero", "1.50", "non_canonical_decimal"),
    ("exponent", "1e-8", "non_canonical_decimal"),
    ("negative-zero", "-0", "non_canonical_decimal"),
    ("leading-plus", "+1", "non_canonical_decimal"),
    ("scale-29", "0." + "0" * 28 + "1", "decimal_out_of_range"),
    # 1.5 is exact in binary, so the JSON number reads the same in every parser.
    ("json-number", 1.5, "binary_float"),
)
LARGEST_DECIMAL = "79228162514264337593543950335"  # 2**96 - 1


def _utc_vectors() -> list[dict[str, Any]]:
    vectors = []
    for vector_id, epoch_ns, rendered in UTC_INSTANTS:
        if render_utc_nanos(epoch_ns) != rendered:
            raise RuntimeError(f"{vector_id}: the runner renders {render_utc_nanos(epoch_ns)}")
        batch = signed_batch(
            vector_id,
            [lifecycle_fact(epoch_ns), runtime_log_fact(epoch_ns)],
            emitted_at=rendered,
        )
        vectors.append(
            {
                "id": vector_id,
                "origin": "producer-canonical",
                "covers": ["UTC rendering of signed instants"],
                "producer_input": {"occurred_at_epoch_ns": epoch_ns},
                "raw": raw(batch),
                "expected": accept(batch, typed_roundtrip_equal=True),
            }
        )
    for vector_id, lexeme, covers in (
        ("utc-six-digit-fraction", "2026-10-04T01:02:03.632000Z", "isoformat microseconds"),
        ("utc-nine-digit-fraction", "2026-10-04T01:02:03.632000000Z", "fixed nine digits"),
    ):
        facts = [lifecycle_fact(MILLISECOND_NS), runtime_log_fact(MILLISECOND_NS)]
        facts[0]["occurred_at"] = facts[0]["observed_at"] = lexeme
        facts[1]["occurred_at"] = lexeme
        batch = signed_batch(vector_id, facts, emitted_at=lexeme)
        vectors.append(
            {
                "id": vector_id,
                "origin": "tolerance",
                "covers": [f"a former runner spelling of an instant ({covers})"],
                "raw": raw(batch),
                "expected": accept(batch, typed_roundtrip_equal=False),
            }
        )
    return vectors


def runner_fact_vectors() -> list[dict[str, Any]]:
    vectors = _utc_vectors()

    reopened = bridged_position_closes(NETTING_EVENTS)
    batch = signed_batch(
        "netting-reopen-two-lifecycles", reopened, emitted_at="2026-10-04T13:43:00Z"
    )
    vectors.append(
        {
            "id": "netting-reopen-two-lifecycles",
            "origin": "producer-canonical",
            "covers": ["NETTING reopen: one engine position slot, two lifecycles"],
            "producer_input": {"position_closed_events": list(NETTING_EVENTS)},
            "raw": raw(batch),
            "expected": accept(batch, typed_roundtrip_equal=True),
        }
    )

    reused = "91000000-0000-4000-8000-000000000001"
    prior = signed_batch(
        "netting-reused-position-id",
        [_closed(reused, "9", "92000000-0000-4000-8000-000000000001")],
        emitted_at="2026-10-04T13:44:00Z",
    )
    second = signed_batch(
        "netting-reused-position-id",
        [_closed(reused, "-6", "92000000-0000-4000-8000-000000000002")],
        emitted_at="2026-10-04T13:45:00Z",
        source_seq_start=2,
    )
    vectors.append(
        {
            "id": "netting-reused-position-id",
            "origin": "tolerance",
            "covers": ["two different closes under one position_id"],
            "raw_prior": [raw(prior)],
            "raw": raw(second),
            "expected": reject("identity_conflict", "projection"),
        }
    )

    for vector_id, value, error_class, covers in (
        ("realized-pnl-scientific-string", "1e-8", "non_canonical_decimal", "exponent spelling"),
        ("decimal-trailing-zero", "1.50", "non_canonical_decimal", "trailing fractional zero"),
        ("decimal-negative-zero", "-0", "non_canonical_decimal", "signed zero"),
        # 1.5 is exact in binary, so the JSON number reads the same in every parser.
        ("realized-pnl-binary-float", 1.5, "binary_float", "JSON number"),
    ):
        fact = _closed(
            "91000000-0000-4000-8000-000000000002", value, "92000000-0000-4000-8000-000000000003"
        )
        batch = signed_batch(vector_id, [fact], emitted_at="2026-10-04T13:46:00Z")
        vectors.append(
            {
                "id": vector_id,
                "origin": "tolerance",
                "covers": [f"position_closed.realized_pnl {covers}"],
                "raw": raw(batch),
                "expected": reject(error_class, "decode"),
            }
        )

    scientific = position_closed(
        event_id=UUID("92000000-0000-4000-8000-000000000004"),
        position_id=UUID("91000000-0000-4000-8000-000000000003"),
        realized_pnl=Decimal("1E-8"),
        currency="USDT",
        opened_at="2026-08-06T07:00:00Z",
        closed_at="2026-08-06T07:01:00Z",
    )
    batch = signed_batch(
        "decimal-from-scientific-input", [scientific], emitted_at="2026-10-04T13:47:00Z"
    )
    vectors.append(
        {
            "id": "decimal-from-scientific-input",
            "origin": "producer-canonical",
            "covers": ["a decimal held in exponent form is written in plain notation"],
            "producer_input": {"realized_pnl": "1E-8"},
            "raw": raw(batch),
            "expected": accept(batch, typed_roundtrip_equal=True),
        }
    )

    fill = execution_fill(
        venue="BINANCE",
        venue_trade_id="T-1",
        venue_order_id="V-1",
        instrument="BTCUSDT-PERP",
        side="BUY",
        quantity="0.5",
        price="60000",
        fee="0.01",
        currency="USDT",
        occurred_at="2026-10-04T13:48:00Z",
        client_order_id=None,
        event_id=UUID("92000000-0000-4000-8000-000000000005"),
    )
    batch = signed_batch("optional-null", [fill], emitted_at="2026-10-04T13:48:01Z")
    vectors.append(
        {
            "id": "optional-null",
            "origin": "producer-canonical",
            "covers": ["a required nullable field written as null enters the digest"],
            "producer_input": {"client_order_id": None},
            "raw": raw(batch),
            "expected": accept(batch, typed_roundtrip_equal=True),
        }
    )

    batch = signed_batch(
        "unknown-field", [lifecycle_fact(WHOLE_SECOND_NS)], emitted_at="2026-10-04T13:49:00Z"
    )
    vectors.append(
        {
            "id": "unknown-field",
            "origin": "tolerance",
            "covers": ["a top-level member the contract does not define"],
            "raw": raw({**batch, "x_unknown": True}),
            "expected": reject("unknown_field", "decode"),
        }
    )

    # A free-text field: both sides keep control characters there, so the vector
    # tests escaping alone. Identifier fields refuse control characters on the
    # consumer side, which the vectors do not paper over.
    escaped = runtime_log_fact(WHOLE_SECOND_NS, message=STRING_ESCAPES)
    batch = signed_batch("string-escapes", [escaped], emitted_at="2026-10-04T13:50:01Z")
    vectors.append(
        {
            "id": "string-escapes",
            "origin": "producer-canonical",
            "covers": ["control character, tab, quote, backslash, accented letter and emoji"],
            "producer_input": {"runtime_log_message": STRING_ESCAPES},
            "raw": raw(batch),
            "expected": accept(batch, typed_roundtrip_equal=True),
        }
    )

    vectors.extend(_identifier_vectors())
    vectors.extend(_lineage_vectors())
    vectors.extend(_decimal_spelling_vectors())
    vectors.extend(_decimal_range_vectors())
    vectors.extend(_omitted_nullable_vectors())
    opening_vectors = _opening_inventory_vectors()
    vectors.extend(opening_vectors)
    vectors.extend(_opening_release_vectors(opening_vectors))

    largest = 9_223_372_036_854_775_807
    batch = signed_batch(
        "integer-i64-max",
        [lifecycle_fact(WHOLE_SECOND_NS)],
        emitted_at="2026-10-04T13:51:00Z",
        source_seq_start=largest,
    )
    vectors.append(
        {
            "id": "integer-i64-max",
            "origin": "producer-canonical",
            "covers": ["the largest sequence a signed 64-bit store column holds"],
            "producer_input": {"source_seq_start": largest},
            "raw": raw(batch),
            "expected": accept(batch, typed_roundtrip_equal=True),
        }
    )
    return vectors


def _execution_fill(**overrides: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "venue": "BINANCE",
        "venue_trade_id": "T-1",
        "venue_order_id": "V-1",
        "instrument": "BTCUSDT-PERP",
        "side": "BUY",
        "quantity": "0.5",
        "price": "60000",
        "fee": "0.01",
        "currency": "USDT",
        "occurred_at": "2026-10-04T13:48:00Z",
        "client_order_id": None,
        "event_id": UUID(FILL_EVENT),
    }
    arguments.update(overrides)
    return execution_fill(**arguments)


def _equity(amount: Any) -> dict[str, Any]:
    return equity_snapshot(
        event_id=UUID("92000000-0000-4000-8000-000000000006"),
        amount=amount,
        currency="USDT",
        observed_at="2026-10-04T13:52:00Z",
        trading_gate="awaiting_release",
        account_inventory=unavailable_opening_inventory(authority(), "binance"),
    )


def _position_snapshot() -> dict[str, Any]:
    return position_snapshot(
        event_id=UUID("92000000-0000-4000-8000-000000000007"),
        positions=[
            {"instrument": "BTCUSDT-PERP", "quantity": "1", "mark_price": "1", "currency": "USDT"}
        ],
        observed_at="2026-10-04T13:53:00Z",
    )


def _opening_release_vectors(opening_vectors: list[dict[str, Any]]) -> list[dict[str, Any]]:
    from custos.core.runner_opening_release_fact import opening_release_fact

    artifact = json.loads(
        (ROOT / "docs/authority/runner-fact-opening-release-golden-v1.json").read_text()
    )
    manifest = artifact["capability_manifest"]
    auth = replace(authority(), capability_manifest_digest=_sha256(_canonical(manifest)))
    arguments = {
        "release_id": "90000000-0000-4000-8000-000000000001",
        "release_command_event_id": "90000000-0000-4000-8000-000000000002",
        "basis_version_digest": "f" * 64,
        "outcome": "refused",
        "reason": "inventory_unproven",
        "amount": "0",
        "currency": "USDT",
        "observed_at": "2026-11-04T00:00:00Z",
        "account_inventory": unavailable_opening_inventory(auth, "binance"),
    }
    refused = opening_release_fact(authority=auth, **arguments)
    cash_vector = next(v for v in opening_vectors if v["id"] == "opening-native-cash-parser-only")
    cash = json.loads(cash_vector["raw"])["facts"][0]["account_inventory"]
    cash["capability_binding"]["capability_manifest_digest"] = auth.capability_manifest_digest
    acknowledged_arguments = {
        **arguments,
        "outcome": "acknowledged",
        "reason": None,
        "amount": "1234.5",
        "account_inventory": cash,
    }
    acknowledged = opening_release_fact(authority=auth, **acknowledged_arguments)
    vectors = []

    def vector(name, fact, *, expected=None, producer_input=None):
        batch = signed_batch(name, [fact], emitted_at="2026-11-04T00:00:01Z", auth=auth)
        item = {
            "id": name,
            "origin": "producer-canonical" if producer_input is not None else "tolerance",
            "covers": ["closed opening decision and unchanged signed stream authority"],
            "capability_manifest": manifest,
            "raw": raw(batch),
            "expected": expected or accept(batch, typed_roundtrip_equal=True),
        }
        if producer_input is not None:
            item["producer_input"] = {"opening_decision": producer_input}
        vectors.append(item)

    vector("opening-release-refused-unavailable", refused, producer_input=arguments)
    # The signed parser fixture is valid; no complete native runtime model has
    # been registered, so full admission must still refuse its synthetic model.
    vector(
        "opening-release-acknowledged-parser-only",
        acknowledged,
        expected=reject("capability_mismatch", "admission"),
        producer_input=acknowledged_arguments,
    )
    changes = (
        ("unknown-field", lambda f: f.update(unknown=True), False),
        ("unknown-outcome", lambda f: f.update(outcome="released"), False),
        ("refused-without-reason", lambda f: f.update(reason=None), False),
        ("unknown-reason", lambda f: f.update(reason="unknown"), False),
        (
            "nil-release",
            lambda f: f.update(release_id="00000000-0000-0000-0000-000000000000"),
            False,
        ),
        (
            "nil-command",
            lambda f: f.update(release_command_event_id="00000000-0000-0000-0000-000000000000"),
            False,
        ),
        ("missing-command", lambda f: f.pop("release_command_event_id"), False),
        ("uppercase-basis", lambda f: f.update(basis_version_digest="F" * 64), False),
        ("negative-equity", lambda f: f.update(amount="-1"), False),
        ("noncanonical-equity", lambda f: f.update(amount="1.0"), False),
        (
            "equity-mantissa-overflow",
            lambda f: f.update(amount="79228162514264337593543950336"),
            True,
        ),
        (
            "wrong-event-identity",
            lambda f: f.update(event_id="90000000-0000-4000-8000-000000000009"),
            True,
        ),
        (
            "acknowledged-unavailable",
            lambda f: f.update(outcome="acknowledged", reason=None),
            False,
        ),
    )
    for name, change, coarse in changes:
        fact = copy.deepcopy(refused)
        change(fact)
        expected = reject("invariant_violation" if coarse else "schema_violation", "decode")
        if coarse:
            expected.update(SCHEMA_COARSE)
        vector("opening-release-" + name, fact, expected=expected)
    for name, change, coarse in (
        ("acknowledged-with-reason", lambda f: f.update(reason="inventory_unproven"), False),
        ("acknowledged-wrong-equity", lambda f: f.update(amount="1"), True),
        ("acknowledged-wrong-time", lambda f: f.update(observed_at="2026-11-04T00:00:01Z"), True),
    ):
        fact = copy.deepcopy(acknowledged)
        change(fact)
        expected = reject("invariant_violation" if coarse else "schema_violation", "decode")
        if coarse:
            expected.update(SCHEMA_COARSE)
        vector("opening-release-" + name, fact, expected=expected)
    return vectors


def _identifier_vectors() -> list[dict[str, Any]]:
    vectors = []
    for vector_id, value, outcome, extra in IDENTIFIER_VECTORS:
        if outcome == "accept":
            fact = _execution_fill(venue_trade_id=value)
        else:
            fact = _execution_fill()
            fact["venue_trade_id"] = value
        batch = signed_batch(vector_id, [fact], emitted_at="2026-10-04T13:48:02Z")
        vector: dict[str, Any] = {
            "id": vector_id,
            "origin": "producer-canonical" if outcome == "accept" else "tolerance",
            "covers": [
                "execution_fill.venue_trade_id against the consumer's identifier bound: "
                "256 UTF-8 bytes, no control character"
            ],
        }
        if outcome == "accept":
            vector["producer_input"] = {"venue_trade_id": value}
        vector["raw"] = raw(batch)
        vector["expected"] = (
            accept(batch, typed_roundtrip_equal=True)
            if outcome == "accept"
            else {**reject("schema_violation", "decode"), **(extra or {})}
        )
        vectors.append(vector)
    return vectors


def _decimal_spelling_vectors() -> list[dict[str, Any]]:
    vectors = []
    fields: tuple[tuple[str, Callable[[], dict[str, Any]], Callable[[dict, Any], None]], ...] = (
        ("execution-fill-price", _execution_fill, lambda fact, v: fact.update(price=v)),
        ("equity-amount", lambda: _equity("100"), lambda fact, v: fact.update(amount=v)),
        (
            "position-mark-price",
            _position_snapshot,
            lambda fact, v: fact["positions"][0].update(mark_price=v),
        ),
    )
    for field_id, build, place in fields:
        for spelling_id, value, error_class in DECIMAL_SPELLINGS:
            vector_id = f"{field_id}-{spelling_id}"
            fact = build()
            place(fact, value)
            batch = signed_batch(vector_id, [fact], emitted_at="2026-10-04T13:54:00Z")
            vectors.append(
                {
                    "id": vector_id,
                    "origin": "tolerance",
                    "covers": [f"a decimal spelling the runner never writes ({spelling_id})"],
                    "raw": raw(batch),
                    "expected": reject(error_class, "decode"),
                }
            )
    return vectors


def _decimal_range_vectors() -> list[dict[str, Any]]:
    vectors = []
    for vector_id, amount, covers in (
        ("decimal-largest-mantissa", LARGEST_DECIMAL, "the largest mantissa, 2**96 - 1"),
        ("decimal-scale-28", "0." + "0" * 27 + "1", "28 fractional digits"),
    ):
        batch = signed_batch(vector_id, [_equity(amount)], emitted_at="2026-10-04T13:55:00Z")
        vectors.append(
            {
                "id": vector_id,
                "origin": "producer-canonical",
                "covers": [f"equity_snapshot.amount at the edge of the decimal type: {covers}"],
                "producer_input": {"equity_amount": amount},
                "raw": raw(batch),
                "expected": accept(batch, typed_roundtrip_equal=True),
            }
        )
    for vector_id, amount, covers, extra in (
        ("decimal-mantissa-overflow", "79228162514264337593543950336", "2**96", SCHEMA_COARSE),
        ("decimal-thirty-digits", "1" + "0" * 29, "30 digits", None),
    ):
        fact = _equity("1")
        fact["amount"] = amount
        batch = signed_batch(vector_id, [fact], emitted_at="2026-10-04T13:55:01Z")
        vectors.append(
            {
                "id": vector_id,
                "origin": "tolerance",
                "covers": [f"equity_snapshot.amount past the decimal type: {covers}"],
                "raw": raw(batch),
                "expected": {**reject("decimal_out_of_range", "decode"), **(extra or {})},
            }
        )
    return vectors


BINANCE_ACCOUNT_UID = 401234567
BINANCE_SERVER_TIME_MS = 1793750400120


# The runtime image of the capability at CAPABILITY_MANIFEST_PATH, as an inventory names it.
DECLARED_IMAGE_DIGEST = "7" * 64


def _registered_manifest() -> dict[str, Any]:
    """The capability a consumer uses for a vector that brings none of its own."""

    return json.loads(CAPABILITY_MANIFEST_PATH.read_text(encoding="utf-8"))


def _binance_inventory(
    auth: RunnerFactAuthority,
    *,
    network: str,
    uid: int = BINANCE_ACCOUNT_UID,
    server_time_ms: int = BINANCE_SERVER_TIME_MS,
    balances: Sequence[tuple[str, str]] = (("USDT", "1234.5"),),
    positions: Sequence[Mapping[str, Any]] = (),
    orders: Sequence[Mapping[str, Any]] = (),
    coherent: bool = True,
) -> dict[str, Any]:
    """One complete Binance USD-M inventory; opened positions leave its equity unproven."""

    inventory = unavailable_opening_inventory(auth, "binance_perpetual")
    source = {"kind": "binance_usdm_account", "network": network, "account_uid": uid}
    capture = {
        "kind": "binance_usdm_bracket",
        "server_time_ms": server_time_ms,
        "read_window_ms": 640,
        "state_digest": "5" * 64,
        "multi_assets_margin": False,
        "dual_side_position": False,
    }
    inventory["status"] = "observed"
    inventory["scope"]["source"] = source
    inventory["native_capture"] = capture
    inventory["capability_binding"].update(
        capture_api_revision=BINANCE_CAPTURE_API,
        model_revision=BINANCE_CAPTURE_MODEL,
        mapping_revision=BINANCE_CASH_MAPPING,
        runtime_artifact_digest=DECLARED_IMAGE_DIGEST,
    )
    rows = {
        "identity": [{"kind": "binance_account", "network": network, "account_uid": uid}],
        "balances": [
            {
                "raw_asset_id": None,
                "raw_asset_code": code,
                "native_currency": None,
                "namespace": "binance.usdm",
                "denomination": "USDT" if code == "USDT" else None,
                "mapping_revision": BINANCE_CASH_MAPPING if code == "USDT" else None,
                "total": total,
                "locked": None,
                "collateral": None,
                "available": None,
            }
            for code, total in balances
        ],
        "liabilities": [],
        "positions": [dict(row) for row in positions],
        "ordinary_orders": [dict(row) for row in orders],
    }
    for name, dimension in rows.items():
        inventory["observations"][name].update(
            status="observed", rows=dimension, pagination="owner_full", reason=None
        )
    inventory["completeness"] = dict.fromkeys(inventory["completeness"], True)
    inventory["inventory_complete"] = coherent
    inventory["reasons"] = [] if coherent else ["independent_risk_observation"]
    inventory["equity_binding"] = {
        "status": "coherent" if coherent else "unproven",
        "capture_token": None,
        "currency": "USDT" if coherent else None,
        "amount": dict(balances).get("USDT", "0") if coherent else None,
        "observed_at": None,
        "valuation_rule": "settlement_cash_total_v1" if coherent else None,
        "reason": None if coherent else "independent_risk_observation",
    }
    return _bind_binance_boundary(inventory)


def _bind_binance_boundary(inventory: dict[str, Any]) -> dict[str, Any]:
    """Recompute the token and time every dimension carries from the capture."""

    token = native_capture_token(inventory["scope"]["source"], inventory["native_capture"])
    at = render_utc_nanos(inventory["native_capture"]["server_time_ms"] * 10**6)
    for read in inventory["observations"].values():
        if read["status"] == "observed":
            read.update(capture_token=token, source_time=at)
    if inventory["equity_binding"]["status"] == "coherent":
        inventory["equity_binding"].update(capture_token=token, observed_at=at)
    return inventory


def _binance_position(instrument: str = "ETHUSDT", quantity: str = "-0.05") -> dict[str, Any]:
    return {
        "position_id": f"{instrument}:BOTH",
        "instrument": instrument,
        "quantity": quantity,
        "active": True,
        "position_side": "BOTH",
        "average_entry_price": None,
        "settlement_currency": "USDT",
    }


def _binance_order(order_id: str, **overrides: Any) -> dict[str, Any]:
    algo = order_id.startswith("algo:")
    return {
        "order_id": order_id,
        "instrument": "ETHUSDT",
        "side": "BUY",
        "order_type": "STOP_MARKET" if algo else "LIMIT",
        "status": "NEW",
        "original_quantity": "0.05",
        "executed_quantity": "0",
        "price": None if algo else "2500.1",
        "client_order_id": None,
        "venue_order_id": order_id.partition(":")[2],
        "trigger_price": "4100" if algo else None,
        "in_matching_engine": None,
        "pending": None,
        **overrides,
    }


def _binance_inventory_vectors(vector: Callable[..., None]) -> None:
    auth = replace(authority(), trading_mode="testnet")
    vector = partial(vector, auth=auth)
    flat = _binance_inventory(auth, network="testnet")
    held = _binance_inventory(
        auth,
        network="testnet",
        balances=(("USDT", "1230.25"), ("BNB", "0.4")),
        positions=(_binance_position(),),
        orders=(_binance_order("order:1"), _binance_order("algo:1")),
        coherent=False,
    )
    held_time = render_utc_nanos(BINANCE_SERVER_TIME_MS * 10**6)

    vector("opening-binance-flat-cash", flat, "accept")
    live = replace(auth, trading_mode="live")
    vector(
        "opening-binance-live-flat-cash",
        _binance_inventory(live, network="mainnet"),
        "accept",
        auth=live,
    )
    vector("opening-binance-open-account", held, "accept", observed_at=held_time)
    # The Binance model names the capability's own runtime image and no registered wheel.
    wheel = "e" * 64
    registered = _registered_manifest()
    listed = copy.deepcopy(registered)
    listed["runner_fact_contracts"]["risk"]["opening_inventory"]["runtime_artifact_digests"] = [
        wheel
    ]
    development = copy.deepcopy(registered)
    development["runtime"].update(
        distribution="development", image_digest=None, source_revision=None
    )
    for name, digest, manifest in (
        ("another-image", DECLARED_IMAGE_DIGEST[:-1] + "6", None),
        ("registered-wheel", wheel, listed),
        ("development-runtime", DECLARED_IMAGE_DIGEST, development),
    ):
        other = copy.deepcopy(flat)
        other["capability_binding"]["runtime_artifact_digest"] = digest
        vector(f"opening-binance-{name}", other, "unregistered", capability_manifest=manifest)
    prefixed = copy.deepcopy(flat)
    prefixed["capability_binding"]["runtime_artifact_digest"] = "sha256:" + DECLARED_IMAGE_DIGEST
    vector("opening-binance-prefixed-image", prefixed, "reject")
    vector(
        "opening-binance-no-settlement-balance",
        _binance_inventory(auth, network="testnet", balances=()),
        "accept",
        risk_amount="0",
    )
    vector(
        "opening-binance-largest-uid",
        _binance_inventory(auth, network="testnet", uid=BINANCE_ACCOUNT_UID_MAX),
        "accept",
    )
    # The boundary time keeps no fraction on a whole second and three digits otherwise.
    for name, server_time_ms in (("whole-second", 1793750400000), ("millisecond", 1793750400194)):
        vector(
            f"opening-binance-time-{name}",
            _binance_inventory(auth, network="testnet", server_time_ms=server_time_ms),
            "accept",
        )
    vector(
        "opening-binance-time-at-emission",
        _binance_inventory(auth, network="testnet", server_time_ms=1793750401000),
        "accept",
    )
    # The rule crosses the envelope and the fact, so the schema cannot state it.
    vector(
        "opening-binance-time-after-emission",
        _binance_inventory(auth, network="testnet", server_time_ms=1793750401001),
        "reject",
        coarse=True,
        error="invariant_violation",
    )
    rows_limit = [_binance_order(f"order:{i + 1}") for i in range(MAX_INVENTORY_ROWS)]
    vector(
        "opening-binance-most-rows",
        _binance_inventory(auth, network="testnet", orders=rows_limit, coherent=False),
        "accept",
        observed_at=held_time,
    )
    unreadable = unavailable_opening_inventory(auth, "binance_perpetual", "source_unavailable")
    vector("opening-binance-unreadable", unreadable, "accept")
    moved = copy.deepcopy(held)
    moved["native_capture"] = None
    moved["completeness"] = {**dict.fromkeys(moved["completeness"]), "common_boundary": False}
    moved["reasons"] = ["common_boundary_unverified"]
    for read in moved["observations"].values():
        read.update(capture_token=None, source_time=None)
    vector("opening-binance-state-moved", moved, "accept", observed_at=held_time)

    def source(**fields: Any) -> Callable[[dict[str, Any]], None]:
        return lambda i: (
            i["scope"]["source"].update(fields),
            i["observations"]["identity"]["rows"][0].update(fields),
        )

    def capture(**fields: Any) -> Callable[[dict[str, Any]], None]:
        return lambda i: i["native_capture"].update(fields)

    def row(dimension: str, **fields: Any) -> Callable[[dict[str, Any]], None]:
        return lambda i: i["observations"][dimension]["rows"][0].update(fields)

    refused = (
        ("no-source", flat, lambda i: i["scope"].update(source=None), True),
        ("network-differs-from-mode", flat, source(network="mainnet"), True),
        ("spot-connector", flat, lambda i: i["scope"].update(connector="binance"), True),
        ("uid-zero", flat, source(account_uid=0), False),
        ("uid-too-large", flat, source(account_uid=BINANCE_ACCOUNT_UID_MAX + 1), False),
        ("uid-text", flat, source(account_uid=str(BINANCE_ACCOUNT_UID)), False),
        ("identity-differs", flat, row("identity", account_uid=BINANCE_ACCOUNT_UID + 1), True),
        (
            "capture-names-a-node",
            flat,
            capture(node_instance_id="90000000-0000-4000-8000-000000000002"),
            False,
        ),
        ("multi-assets-margin", flat, capture(multi_assets_margin=True), False),
        ("hedge-mode", flat, capture(dual_side_position=True), False),
        (
            "read-window-too-long",
            flat,
            capture(read_window_ms=BINANCE_READ_WINDOW_MAX_MS + 1),
            False,
        ),
        (
            "wrong-model",
            flat,
            lambda i: i["capability_binding"].update(model_revision=PAPERTRADE_CAPTURE_MODEL),
            True,
        ),
        (
            "undeclared-image",
            flat,
            lambda i: i["capability_binding"].update(runtime_artifact_digest=None),
            True,
        ),
        (
            "pagination-not-exhausted",
            flat,
            lambda i: i["observations"]["ordinary_orders"].update(pagination="unknown"),
            True,
        ),
        (
            "liabilities-not-applicable",
            flat,
            lambda i: i["observations"]["liabilities"].update(
                status="not_applicable", rows=None, reason="model_not_applicable"
            ),
            True,
        ),
        ("negative-balance-owes-nothing", held, row("balances", total="-1"), True),
        ("native-currency-row", flat, row("balances", namespace="native.currency"), True),
        (
            "native-currency-metadata",
            flat,
            row(
                "balances",
                native_currency={"precision": 8, "currency_type": "CRYPTO", "iso4217": 0},
            ),
            True,
        ),
        (
            "open-account-claims-complete",
            held,
            lambda i: i.update(inventory_complete=True),
            True,
        ),
        ("hedge-position", held, row("positions", position_side="SHORT"), True),
        ("closed-position", held, row("positions", quantity="0"), True),
        ("position-entry-price", held, row("positions", average_entry_price="4000"), True),
        ("order-without-prefix", held, row("ordinary_orders", order_id="1"), True),
        ("order-number-differs", held, row("ordinary_orders", venue_order_id="2"), True),
        (
            "repeated-order",
            held,
            lambda i: i["observations"]["ordinary_orders"].update(
                rows=[_binance_order("order:1"), _binance_order("order:1")]
            ),
            True,
        ),
        (
            "too-many-rows",
            held,
            lambda i: i["observations"]["ordinary_orders"].update(
                rows=[*rows_limit, _binance_order("order:193")]
            ),
            False,
        ),
    )
    for name, base, mutate, coarse in refused:
        inventory = copy.deepcopy(base)
        mutate(inventory)
        if inventory["scope"]["source"] is not None:
            _bind_binance_boundary(inventory)
        vector(
            f"opening-binance-{name}",
            inventory,
            "reject",
            coarse=coarse,
            observed_at=held_time,
        )
    # These keep the original token, or value an account the rule does not cover.
    vector(
        "opening-binance-window-at-limit",
        _bind_binance_boundary(
            {
                **copy.deepcopy(flat),
                "native_capture": {
                    **flat["native_capture"],
                    "read_window_ms": BINANCE_READ_WINDOW_MAX_MS,
                },
            }
        ),
        "accept",
    )
    stale = copy.deepcopy(flat)
    stale["observations"]["positions"]["capture_token"] = "4" * 64
    vector("opening-binance-token-differs", stale, "reject", coarse=True)
    for name, spelling in (("two", "00.12Z"), ("six", "00.120000Z")):
        respelled = copy.deepcopy(flat)
        for read in respelled["observations"].values():
            read["source_time"] = f"2026-11-04T00:00:{spelling}"
        respelled["equity_binding"]["observed_at"] = f"2026-11-04T00:00:{spelling}"
        vector(f"opening-binance-time-{name}-digits", respelled, "reject", coarse=name == "six")
    for name, change in (
        ("other-asset", {"balances": (("USDT", "1234.5"), ("BNB", "0.4"))}),
        ("position", {"positions": (_binance_position(),)}),
        ("resting-order", {"orders": (_binance_order("order:1"),)}),
    ):
        vector(
            f"opening-binance-coherent-with-{name}",
            _binance_inventory(auth, network="testnet", **change),
            "reject",
            coarse=True,
        )
    disagreeing = copy.deepcopy(flat)
    disagreeing["equity_binding"]["amount"] = "1234"
    vector("opening-binance-cash-differs", disagreeing, "reject", coarse=True, risk_amount="1234")


def _opening_inventory_vectors() -> list[dict[str, Any]]:
    vectors = []

    def vector(
        name,
        inventory,
        outcome,
        *,
        coarse=False,
        error="schema_violation",
        mutate_fact=None,
        auth=None,
        risk_amount="1234.5",
        observed_at=None,
        emitted_at="2026-11-04T00:00:01Z",
        capability_manifest=None,
    ):
        fact = _equity(risk_amount)
        if inventory["scope"]["connector"] == "papertrade":
            fact["currency"] = "USDC"
        if (
            inventory["equity_binding"]["status"] == "coherent"
            and inventory["equity_binding"]["observed_at"] is not None
        ):
            fact["observed_at"] = inventory["equity_binding"]["observed_at"]
        if observed_at is not None:
            fact["observed_at"] = observed_at
        if outcome != "reject":
            fact = equity_snapshot(
                event_id=fact["event_id"],
                amount=fact["amount"],
                currency=fact["currency"],
                observed_at=fact["observed_at"],
                trading_gate="awaiting_release",
                account_inventory=inventory,
            )
        else:
            fact["account_inventory"] = inventory
        if mutate_fact is not None:
            mutate_fact(fact)
        if name == "opening-nested-binary-float":
            safe = copy.deepcopy(fact)
            safe["account_inventory"]["observations"]["balances"]["rows"][0]["total"] = "0.1"
            batch = signed_batch(name, [safe], emitted_at="2026-11-04T00:00:01Z", auth=auth)
            batch["facts"][0]["account_inventory"]["observations"]["balances"]["rows"][0][
                "total"
            ] = 0.1
        else:
            batch = signed_batch(name, [fact], emitted_at=emitted_at, auth=auth)
        expected = (
            accept(batch, typed_roundtrip_equal=True)
            if outcome == "accept"
            else reject("capability_mismatch", "admission")
            if outcome == "unregistered"
            else reject(error, "decode")
        )
        if (
            outcome == "accept"
            and inventory["scope"]["source"] is not None
            and inventory["scope"]["source"]["kind"]
            in {"sandbox_engine", "papertrade_venue_account"}
        ):
            expected = reject("capability_mismatch", "admission")
        if coarse:
            expected.update(SCHEMA_COARSE)
        result = {
            "id": name,
            "origin": "producer-canonical" if outcome != "reject" else "tolerance",
            "covers": ["closed opening inventory acceptance domain and preserved risk equity"],
            "raw": raw(batch),
            "expected": expected,
        }
        if capability_manifest is not None:
            result["capability_manifest"] = capability_manifest
        if outcome != "reject":
            result["producer_input"] = {"opening_inventory": inventory}
        vectors.append(result)

    for connector in ("binance", "binance_perpetual", "okx", "okx_perpetual"):
        vector(
            f"opening-unavailable-{connector}",
            unavailable_opening_inventory(authority(), connector),
            "accept",
        )
    live = replace(authority(), trading_mode="live")
    papertrade = unavailable_opening_inventory(live, "papertrade")
    account = {
        "chain_id": PAPERTRADE_CHAIN_ID,
        "exchange": PAPERTRADE_EXCHANGE,
        "wallet_address": "0x" + "a" * 40,
    }
    papertrade["status"] = "observed"
    papertrade["scope"]["source"] = {"kind": "papertrade_venue_account", "account": account}
    papertrade["capability_binding"].update(
        model_revision=PAPERTRADE_CAPTURE_MODEL,
        capture_api_revision=PAPERTRADE_CAPTURE_API,
    )
    papertrade["observations"]["identity"].update(
        status="observed",
        reason=None,
        block_height=123,
        source_time="2026-11-04T00:00:00Z",
        rows=[{"kind": "papertrade_account", "account": dict(account)}],
    )
    vector("opening-papertrade-account", papertrade, "accept", auth=live)
    mismatch = copy.deepcopy(papertrade)
    mismatch["observations"]["identity"]["rows"][0]["account"]["wallet_address"] = "0x" + "b" * 40
    vector("opening-papertrade-wallet-mismatch", mismatch, "reject", coarse=True, auth=live)
    wrong_chain = copy.deepcopy(papertrade)
    wrong_chain["scope"]["source"]["account"]["chain_id"] = 998
    vector("opening-papertrade-wrong-chain", wrong_chain, "reject", auth=live)
    wrong_model = copy.deepcopy(papertrade)
    wrong_model["capability_binding"]["model_revision"] = "sandbox-account-state-v1"
    vector("opening-papertrade-wrong-model", wrong_model, "reject", coarse=True, auth=live)
    false_complete = copy.deepcopy(papertrade)
    false_complete["completeness"]["identity"] = True
    vector(
        "opening-papertrade-unproven-completeness", false_complete, "reject", coarse=True, auth=live
    )
    from custos.core.runtime_authority import RuntimeAccountIdentity
    from custos.core.runtime_handoff_flat import (
        HandoffFlatWitness,
        PapertradeOpeningObservation,
        PapertradeRewardState,
        PapertradeSettlementCash,
    )

    flat_cash = papertrade_cash_inventory(
        live,
        RuntimeAccountIdentity(connector="papertrade", trading_mode="live", **account),
        PapertradeOpeningObservation(
            HandoffFlatWitness(
                account_material_keccak256="0x" + "a" * 64,
                native_block=121,
                native_covered_block=122,
                native_timestamp=1793750401,
                public_block=123,
                public_timestamp=1793750401,
                finalized_block=120,
                finalized_block_hash="0x" + "b" * 64,
                finalized_timestamp=1793750400,
            ),
            PapertradeSettlementCash(
                "1234.5",
                "90000000-0000-4000-8000-000000000002",
                37,
                "0x" + "c" * 64,
                PapertradeRewardState("1", "0", "0", "0"),
            ),
        ),
        "d" * 64,
    )
    vector("opening-papertrade-flat-cash", flat_cash, "accept", auth=live)
    wrong_cash = copy.deepcopy(flat_cash)
    wrong_cash["observations"]["balances"]["rows"][0]["total"] = "1234"
    vector("opening-papertrade-cash-balance-mismatch", wrong_cash, "reject", coarse=True, auth=live)
    wrong_token = copy.deepcopy(flat_cash)
    wrong_token["observations"]["liabilities"]["capture_token"] = "e" * 64
    vector("opening-papertrade-cash-token-mismatch", wrong_token, "reject", coarse=True, auth=live)
    wrong_boundary = copy.deepcopy(flat_cash)
    wrong_boundary["native_capture"]["finalized_block"] = 122
    vector(
        "opening-papertrade-cash-behind-finality", wrong_boundary, "reject", coarse=True, auth=live
    )
    _binance_inventory_vectors(vector)
    partial = unavailable_opening_inventory(authority(), "binance")
    partial["scope"]["source"] = {
        "kind": "sandbox_engine",
        "incarnation": "90000000-0000-4000-8000-000000000001",
        "client_id": "BINANCE",
        "account_id": "BINANCE-001",
        "venue": "BINANCE",
        "account_type": "CASH",
        "api_revision": "execution-account-capture-v1",
        "model_revision": "sandbox-account-state-v1",
        "runtime_version": "2.0.0",
        "configuration_json": '{"allow_borrowing":false}',
        "configuration_sha256": hashlib.sha256(b'{"allow_borrowing":false}').hexdigest(),
    }
    partial["capability_binding"].update(
        capture_api_revision="execution-account-capture-v1",
        model_revision="sandbox-account-state-v1",
    )
    partial["native_capture"] = {
        "node_instance_id": "90000000-0000-4000-8000-000000000002",
        "environment": "SANDBOX",
        "capture_sequence": 1,
        "observed_at_ns": 1793750400000000000,
        "no_borrowing_model": True,
        "frontier": [{"channel": c, "applied": 0, "admitted": 0} for c in NATIVE_CAPTURE_CHANNELS],
    }
    token = native_capture_token(partial["scope"]["source"], partial["native_capture"])
    partial["status"] = "observed"
    partial["observations"]["balances"].update(
        status="observed",
        reason=None,
        source_time="2026-11-04T00:00:00Z",
        capture_token=token,
        pagination="owner_full",
        rows=[
            {
                "raw_asset_id": None,
                "raw_asset_code": "USDT",
                "native_currency": {"precision": 8, "currency_type": "CRYPTO", "iso4217": 0},
                "namespace": "native.currency",
                "denomination": None,
                "mapping_revision": None,
                "total": "100",
                "locked": "0",
                "collateral": None,
                "available": "100",
            }
        ],
    )
    partial["equity_binding"]["reason"] = "independent_risk_observation"
    for name, amount in (("mantissa-max", LARGEST_DECIMAL), ("scale-28", "0." + "0" * 27 + "1")):
        inventory = copy.deepcopy(partial)
        inventory["observations"]["balances"]["rows"][0]["total"] = amount
        vector(f"opening-nested-{name}", inventory, "accept")
    # Future-shaped native parser fixtures remain unauthorized by the actual manifest.
    cash = copy.deepcopy(partial)
    cash["capability_binding"].update(
        mapping_revision="native_currency_codes_v1", runtime_artifact_digest="e" * 64
    )

    def owner_read(rows):
        return {**cash["observations"]["balances"], "rows": rows}

    source = cash["scope"]["source"]
    cash["observations"]["identity"] = owner_read(
        [
            {
                "kind": "sandbox_account",
                **{
                    k: source[k]
                    for k in (
                        "incarnation",
                        "client_id",
                        "account_id",
                        "venue",
                        "account_type",
                        "configuration_sha256",
                    )
                },
            }
        ]
    )
    cash["observations"].update(positions=owner_read([]), ordinary_orders=owner_read([]))
    cash["observations"]["liabilities"] = owner_read(None)
    cash["observations"]["liabilities"].update(
        status="not_applicable", reason="model_not_applicable"
    )
    balance = cash["observations"]["balances"]["rows"][0]
    balance.update(
        total="1234.5",
        available="1234.5",
        denomination="USDT",
        mapping_revision="native_currency_codes_v1",
    )
    cash["completeness"] = dict.fromkeys(cash["completeness"], True)
    cash["inventory_complete"] = True
    cash["equity_binding"] = {
        "status": "coherent",
        "capture_token": token,
        "currency": "USDT",
        "amount": "1234.5",
        "observed_at": "2026-11-04T00:00:00Z",
        "valuation_rule": "settlement_cash_total_v1",
        "reason": None,
    }
    vector("opening-native-cash-parser-only", cash, "accept")
    zero = copy.deepcopy(cash)
    zero["equity_binding"]["amount"] = "0"
    zero["observations"]["balances"]["rows"] = []
    vector("opening-native-zero-empty-balances-parser-only", zero, "accept", risk_amount="0")
    zero_other = copy.deepcopy(zero)
    zero_other["observations"]["balances"]["rows"] = [
        {
            **balance,
            "raw_asset_code": "BTC",
            "denomination": "BTC",
            "total": "0",
            "available": "0",
        }
    ]
    vector(
        "opening-native-zero-other-known-asset-parser-only", zero_other, "accept", risk_amount="0"
    )
    zero_changes = (
        ("missing-account", lambda i: i["observations"]["identity"].update(rows=[])),
        (
            "unavailable-balances",
            lambda i: i["observations"].update(
                balances=unavailable_opening_inventory(authority(), "binance")["observations"][
                    "balances"
                ]
            ),
        ),
        (
            "incomplete-balances",
            lambda i: (
                i["completeness"].update(balances=False),
                i.update(inventory_complete=False),
            ),
        ),
        (
            "unknown-boundary",
            lambda i: (
                i["completeness"].update(common_boundary=None),
                i.update(inventory_complete=False),
            ),
        ),
        ("unmapped-settlement", lambda i: i["equity_binding"].update(currency="VUSDC")),
        ("nonzero-equity", lambda i: i["equity_binding"].update(amount="1")),
        (
            "other-nonzero-asset",
            lambda i: i["observations"]["balances"].update(
                rows=[
                    {
                        **zero_other["observations"]["balances"]["rows"][0],
                        "total": "1",
                        "available": "1",
                    }
                ]
            ),
        ),
        (
            "unknown-nonzero-asset",
            lambda i: i["observations"]["balances"].update(
                rows=[
                    {
                        **balance,
                        "raw_asset_code": "SOL",
                        "denomination": None,
                        "mapping_revision": None,
                        "total": "1",
                        "available": "1",
                    }
                ]
            ),
        ),
        (
            "nonzero-liability",
            lambda i: i["observations"].update(
                liabilities=owner_read(
                    [
                        {
                            "raw_asset_id": None,
                            "raw_asset_code": "USDT",
                            "namespace": "native.currency",
                            "amount": "1",
                        }
                    ]
                )
            ),
        ),
        (
            "effective-position",
            lambda i: i["observations"].update(
                positions=owner_read(
                    [
                        {
                            "position_id": "P-1",
                            "instrument": "BTCUSDT.BINANCE",
                            "quantity": "1",
                            "active": True,
                            "position_side": "LONG",
                            "average_entry_price": None,
                            "settlement_currency": "USDT",
                        }
                    ]
                )
            ),
        ),
        ("wrong-source", lambda i: i["scope"]["source"].update(account_id="BINANCE-other")),
        ("wrong-token", lambda i: i["observations"]["balances"].update(capture_token="wrong")),
        (
            "wrong-time",
            lambda i: i["observations"]["balances"].update(
                source_time="2026-11-04T00:00:00.000000001Z"
            ),
        ),
    )
    for name, mutate in zero_changes:
        inventory = copy.deepcopy(zero)
        mutate(inventory)
        if name == "wrong-source":
            changed_token = native_capture_token(
                inventory["scope"]["source"], inventory["native_capture"]
            )
            for read in inventory["observations"].values():
                read["capture_token"] = changed_token
            inventory["equity_binding"]["capture_token"] = changed_token
        vector(
            f"opening-native-zero-{name}",
            inventory,
            "reject",
            coarse=True,
            risk_amount="1" if name == "nonzero-equity" else "0",
        )
    native_changes = (
        ("missing-capture", lambda i: i.pop("native_capture"), False),
        ("null-capture", lambda i: i.update(native_capture=None), True),
        ("missing-account-type", lambda i: i["scope"]["source"].pop("account_type"), False),
        ("wrong-environment", lambda i: i["native_capture"].update(environment="LIVE"), False),
        ("bool-sequence", lambda i: i["native_capture"].update(capture_sequence=True), False),
        ("pending-frontier", lambda i: i["native_capture"]["frontier"][0].update(admitted=1), True),
        (
            "duplicate-channel",
            lambda i: i["native_capture"]["frontier"][-1].update(channel="time_events"),
            True,
        ),
        (
            "wrong-time-nanos",
            lambda i: i["native_capture"].update(observed_at_ns=1793750400000000001),
            True,
        ),
        (
            "wrong-config-bytes",
            lambda i: i["scope"]["source"].update(configuration_json="{}"),
            True,
        ),
        (
            "opaque-token",
            lambda i: i["observations"]["balances"].update(capture_token="opaque"),
            True,
        ),
        (
            "currency-collision",
            lambda i: i["observations"]["balances"]["rows"][0]["native_currency"].update(
                precision=2
            ),
            True,
        ),
        ("hidden-capture-member", lambda i: i["native_capture"].update(hidden=True), False),
        (
            "false-no-borrowing",
            lambda i: i["native_capture"].update(no_borrowing_model=False),
            True,
        ),
        (
            "cash-with-missing-positions",
            lambda i: i["observations"].update(
                positions=unavailable_opening_inventory(authority(), "binance")["observations"][
                    "positions"
                ]
            ),
            True,
        ),
        (
            "cash-extra-asset",
            lambda i: i["observations"]["balances"]["rows"].append(
                {
                    **i["observations"]["balances"]["rows"][0],
                    "raw_asset_code": "BTC",
                    "denomination": "BTC",
                    "total": "100",
                    "available": "100",
                }
            ),
            True,
        ),
        (
            "cash-effective-position",
            lambda i: i["observations"].update(
                positions=owner_read(
                    [
                        {
                            "position_id": "P-1",
                            "instrument": "BTCUSDT.BINANCE",
                            "quantity": "1",
                            "active": True,
                            "position_side": "LONG",
                            "average_entry_price": None,
                            "settlement_currency": "USDT",
                        }
                    ]
                )
            ),
            True,
        ),
        (
            "cash-nonzero-liability",
            lambda i: i["observations"].update(
                liabilities=owner_read(
                    [
                        {
                            "raw_asset_id": None,
                            "raw_asset_code": "USDT",
                            "namespace": "native.currency",
                            "amount": "1",
                        }
                    ]
                )
            ),
            True,
        ),
    )
    for name, mutate, coarse in native_changes:
        inventory = copy.deepcopy(cash)
        mutate(inventory)
        # Recompute the descriptor token so semantic counterexamples cannot fail only on a stale digest.
        if inventory.get("native_capture") is not None:
            current_token = native_capture_token(
                inventory["scope"]["source"], inventory["native_capture"]
            )
            for read in inventory["observations"].values():
                if read["status"] != "unavailable" and name != "opaque-token":
                    read["capture_token"] = current_token
            inventory["equity_binding"]["capture_token"] = current_token
        vector(f"opening-native-{name}", inventory, "reject", coarse=coarse)
    nested_changes = (
        ("mantissa-overflow", lambda r: r.update(total="79228162514264337593543950336"), True),
        ("scale-29", lambda r: r.update(total="0." + "0" * 28 + "1"), True),
        ("negative-zero", lambda r: r.update(total="-0"), False),
        ("trailing-zero", lambda r: r.update(total="1.00"), False),
        ("binary-float", lambda r: r.update(total=0.1), False),
        ("asset-65", lambda r: r.update(raw_asset_code="A" * 65), False),
        ("asset-unicode", lambda r: r.update(raw_asset_code="é"), False),
        (
            "unknown-denomination",
            lambda r: r.update(denomination="SOL", mapping_revision="map"),
            False,
        ),
    )
    for name, mutate, coarse in nested_changes:
        inventory = copy.deepcopy(partial)
        mutate(inventory["observations"]["balances"]["rows"][0])
        vector(f"opening-nested-{name}", inventory, "reject", coarse=coarse)
    partial_order_claim = copy.deepcopy(partial)
    partial_order_claim["observations"]["identity"] = copy.deepcopy(
        cash["observations"]["identity"]
    )
    partial_order_claim["capability_binding"] = copy.deepcopy(cash["capability_binding"])
    partial_order_claim["completeness"]["order_kinds"] = True
    vector("opening-native-order-kinds-without-orders", partial_order_claim, "reject", coarse=True)
    for dimension in ("identity", "balances", "liabilities", "positions", "ordinary_orders"):
        inventory = unavailable_opening_inventory(authority(), "binance")
        inventory["observations"][dimension].update(
            status="not_applicable", reason="model_not_applicable"
        )
        vector(f"opening-unknown-source-inapplicable-{dimension}", inventory, "reject", coarse=True)
    changes = (
        ("missing-source", lambda i: i["scope"].pop("source"), False),
        ("unknown-source", lambda i: i["scope"].update(source={"kind": "unknown"}), False),
        ("tenant-65", lambda i: i["scope"].update(tenant_id="a" * 65), False),
        ("tenant-nonascii", lambda i: i["scope"].update(tenant_id="é"), False),
        ("nil-runner", lambda i: i["scope"].update(runner_id=str(UUID(int=0))), True),
        ("generation-bool", lambda i: i["scope"].update(generation=True), False),
        ("complete-without-evidence", lambda i: i.update(inventory_complete=True), True),
        ("coherent-without-capture", lambda i: i["equity_binding"].update(status="coherent"), True),
        ("unknown-completeness", lambda i: i["completeness"].update(hidden=True), False),
        ("null-read-empty-rows", lambda i: i["observations"]["balances"].update(rows=[]), True),
        (
            "unknown-read-field",
            lambda i: i["observations"]["balances"].update(hidden="value"),
            False,
        ),
    )
    for name, mutate, coarse in changes:
        inventory = copy.deepcopy(unavailable_opening_inventory(authority(), "binance"))
        mutate(inventory)
        vector(f"opening-{name}", inventory, "reject", coarse=coarse)
    for field, value in (
        ("tenant_id", "other"),
        ("trading_mode", "live"),
        ("runner_id", "10000000-0000-4000-8000-000000000009"),
        ("deployment_instance_id", "20000000-0000-4000-8000-000000000009"),
        ("deployment_spec_id", "30000000-0000-4000-8000-000000000009"),
        ("deployment_spec_digest", "f" * 64),
        ("generation", GENERATION + 1),
    ):
        inventory = unavailable_opening_inventory(authority(), "binance")
        inventory["scope"][field] = value
        vector(
            f"opening-envelope-mismatch-{field}",
            inventory,
            "reject",
            coarse=True,
            error="invariant_violation",
        )
    for field, value in (
        ("capability_version_id", "50000000-0000-4000-8000-000000000009"),
        ("capability_version", 2),
        ("capability_manifest_digest", "f" * 64),
    ):
        inventory = unavailable_opening_inventory(authority(), "binance")
        inventory["capability_binding"][field] = value
        vector(
            f"opening-capability-header-mismatch-{field}",
            inventory,
            "reject",
            coarse=True,
            error="invariant_violation",
        )
    for field in ("trading_gate", "account_inventory"):
        vector(
            f"opening-missing-{field}",
            unavailable_opening_inventory(authority(), "binance"),
            "reject",
            mutate_fact=lambda fact, name=field: fact.pop(name),
        )
    inventory = unavailable_opening_inventory(authority(), "binance")
    vector("opening-deep-digest-tamper", inventory, "accept")
    tampered = json.loads(vectors[-1]["raw"])
    tampered["facts"][0]["account_inventory"]["reasons"] = ["capture_unavailable"]
    vectors[-1].update(
        origin="tolerance",
        raw=raw(tampered),
        expected={**reject("digest_mismatch", "decode"), **SCHEMA_COARSE},
    )
    return vectors


def _omitted_nullable_vectors() -> list[dict[str, Any]]:
    vectors = []
    for vector_id, fact, member in (
        ("required-nullable-omitted-client-order-id", _execution_fill(), "client_order_id"),
        (
            "required-nullable-omitted-causation-id",
            runtime_log_fact(WHOLE_SECOND_NS),
            "causation_id",
        ),
    ):
        assert fact[member] is None
        del fact[member]
        batch = signed_batch(vector_id, [fact], emitted_at="2026-10-04T13:56:00Z")
        vectors.append(
            {
                "id": vector_id,
                "origin": "tolerance",
                "covers": [f"{member} is required and may be null; leaving it out is refused"],
                "raw": raw(batch),
                "expected": reject("schema_violation", "decode"),
            }
        )
    return vectors


# Order lineage and fill correction. Every fact below is signed on the lineage
# stream; the runner's builders write the accepted ones and an edit of a built
# fact writes each refused one, so a refusal comes from the edit alone.

LINEAGE_ORDER = "O-1"
LINEAGE_SOURCE = "c0000000-0000-4000-8000-0000000000aa"
LINEAGE_SAMPLE: dict[str, Any] = {
    "instrument": "BTCUSDT-PERP.BINANCE",
    "side": "buy",
    "order_type": "limit",
    "time_in_force": "gtc",
    "reduce_only": False,
    "order_purpose": "entry",
    "execution_relation": "original",
    "attribution_source": "order_tag",
    "signal_id": "d0000000-0000-4000-8000-0000000000bb",
    "unattributed_reason": "missing_signal_tag",
    "derived_signal_fact_id": "e0000000-0000-4000-8000-0000000000cc",
    "closes_signal_id": "f0000000-0000-4000-8000-0000000000dd",
    "parent_client_order_id": "O-0",
    "retry_of_client_order_id": "O-00",
    "replaces_client_order_id": "O-000",
    "exec_spawn_id": "O-SPAWN",
    "order_list_id": "OL-1",
    "venue_parent_order_id": "VP-1",
    "contingency_type": "oco",
    "quantity": "100",
    "quantity_multiplier": "0.01",
    "limit_price": "60000",
    "trigger_price": "59000",
    "requested_values_known": True,
    "requested_quantity": "50",
    "requested_limit_price": "61000",
    "requested_trigger_price": "58000",
    "reason_code": "price_band",
    "last_trigger_price": "58500",
    "voided_venue_trade_id": "T-1",
    "correction_id": "C-1",
    "voided_quantity": "30",
    "is_reopened": True,
    "from_reconciliation": False,
    "order_status_after": "partially_filled",
    "leaves_quantity_after": "40",
    "commission_voided": "0.3",
    "commission_voided_currency": "USDT",
    "fill_commission": "0.6",
    "fill_commission_currency": "USDT",
}
_CREATION = (
    "instrument",
    "side",
    "order_type",
    "time_in_force",
    "reduce_only",
    "order_purpose",
    "execution_relation",
    "attribution_source",
    "signal_id",
    "quantity",
    "quantity_multiplier",
    "limit_price",
)
LINEAGE_MINIMAL: dict[str, dict[str, Any]] = {
    "initialized": {name: LINEAGE_SAMPLE[name] for name in _CREATION},
    "refused": {
        **{name: LINEAGE_SAMPLE[name] for name in _CREATION},
        "reason_code": "runner_cap_exceeded",
    },
    "submitted": {},
    "updated": {"quantity": "80", "quantity_multiplier": "0.01"},
    "rejected": {"reason_code": "insufficient_margin"},
    "denied": {"reason_code": "risk_denied"},
    "canceled": {},
    "expired": {},
    "modify_refused": {
        "requested_values_known": True,
        "requested_quantity": "50",
        "quantity_multiplier": "0.01",
        "reason_code": "runner_cap_exceeded",
    },
    "modify_rejected": {"requested_values_known": False, "reason_code": "venue_rejected"},
    "cancel_rejected": {"reason_code": "order_not_found"},
    "fill_voided": {
        name: LINEAGE_SAMPLE[name]
        for name in (
            "instrument",
            "voided_venue_trade_id",
            "correction_id",
            "voided_quantity",
            "quantity_multiplier",
            "is_reopened",
            "from_reconciliation",
            "order_status_after",
            "leaves_quantity_after",
        )
    },
}
_BASE_OF = {
    "quantity": "base_quantity",
    "requested_quantity": "requested_base_quantity",
    "voided_quantity": "voided_base_quantity",
    "leaves_quantity_after": "leaves_base_quantity_after",
}
# Fields the schema only takes together (its dependentRequired): a native
# quantity and its base quantity, a requested quantity with its multiplier, and
# each commission amount with its currency. A vector that adds one of them adds
# all, so the field's absence from an event is the only thing refused.
_PAIRED: dict[str, tuple[str, ...]] = {
    **{native: (native, base) for native, base in _BASE_OF.items()},
    **{base: (native, base) for native, base in _BASE_OF.items()},
    "requested_quantity": ("requested_quantity", "requested_base_quantity", "quantity_multiplier"),
    "requested_base_quantity": (
        "requested_quantity",
        "requested_base_quantity",
        "quantity_multiplier",
    ),
    "commission_voided": ("commission_voided", "commission_voided_currency"),
    "commission_voided_currency": ("commission_voided", "commission_voided_currency"),
    "fill_commission": ("fill_commission", "fill_commission_currency"),
    "fill_commission_currency": ("fill_commission", "fill_commission_currency"),
}


def order_event(event: str, **fields: Any) -> dict[str, Any]:
    """An order event the runner's builder writes on the lineage stream."""

    given = {**LINEAGE_MINIMAL[event], **fields}
    return order_event_fact(
        lineage_authority(),
        order_event=event,
        client_order_id=LINEAGE_ORDER,
        source_event_id=given.pop("source_event_id", LINEAGE_SOURCE),
        occurred_at=given.pop("occurred_at", "2026-10-19T08:00:00.123456Z"),
        **{name: value for name, value in given.items() if value is not None},
    )


def correction(**fields: Any) -> dict[str, Any]:
    given: dict[str, Any] = {
        "fill_id": "a0000000-0000-4000-8000-000000000011",
        "venue": "BINANCE",
        "voided_venue_trade_id": "T-1",
        "instrument": "BTCUSDT-PERP.BINANCE",
        "order_side": "buy",
        "last_px": "60000",
        "source_event_id": LINEAGE_SOURCE,
        "correction_id": "C-1",
        "voided_quantity": "30",
        "quantity_multiplier": "0.01",
        "is_reopened": True,
        "from_reconciliation": False,
        "occurred_at": "2026-10-19T08:00:00.123456Z",
        **fields,
    }
    return fill_correction_fact(
        lineage_authority(), **{name: value for name, value in given.items() if value is not None}
    )


def _wire(fact: dict[str, Any], field: str, value: Any) -> None:
    """Set a field on a built fact, with its base quantity when it has one."""

    fact[field] = value
    base = _BASE_OF.get(field)
    multiplier = fact.get("quantity_multiplier")
    if base is not None and multiplier is not None:
        product = format(Decimal(value) * Decimal(multiplier), "f")
        if "." in product:
            product = product.rstrip("0").rstrip(".")
        fact[base] = product


def _lineage_vector(
    vector_id: str,
    covers: str,
    facts: list[dict[str, Any]],
    expected: dict[str, Any] | None = None,
    producer_input: dict[str, Any] | None = None,
) -> dict[str, Any]:
    batch = signed_batch(
        vector_id, facts, emitted_at="2026-10-19T08:00:01Z", auth=lineage_authority()
    )
    vector: dict[str, Any] = {
        "id": vector_id,
        "origin": "producer-canonical" if expected is None else "tolerance",
        "covers": [covers],
    }
    if expected is None:
        vector["producer_input"] = producer_input or {}
    vector["raw"] = raw(batch)
    vector["expected"] = accept(batch, typed_roundtrip_equal=True) if expected is None else expected
    return vector


def _add_with_partners(fact: dict[str, Any], field: str) -> None:
    """Add a field to a built fact together with every field the schema requires
    beside it, each with a value valid on its own."""

    group = _PAIRED.get(field, (field,))
    if "quantity_multiplier" in group and "quantity_multiplier" not in fact:
        fact["quantity_multiplier"] = LINEAGE_SAMPLE["quantity_multiplier"]
    multiplier = Decimal(fact.get("quantity_multiplier", LINEAGE_SAMPLE["quantity_multiplier"]))
    for name in group:
        if name in fact:
            continue
        if name in _BASE_OF:
            fact[name] = LINEAGE_SAMPLE[name]
            product = format(Decimal(LINEAGE_SAMPLE[name]) * multiplier, "f")
            fact[_BASE_OF[name]] = product.rstrip("0").rstrip(".") if "." in product else product
        elif name not in _BASE_OF.values():
            fact[name] = LINEAGE_SAMPLE[name]


def _matrix_vectors() -> list[dict[str, Any]]:
    """One vector per cell of the field-by-event matrix: every field an event must
    not carry, and every field it must, a base quantity on its own included. A
    forbidden field comes with its schema partners, so only the event refuses it."""

    vectors = []
    wire_fields = [*LINEAGE_SAMPLE, *_BASE_OF.values()]
    native_of = {base: native for native, base in _BASE_OF.items()}
    for event in ORDER_EVENTS:
        vectors.append(
            _lineage_vector(
                f"order-event-{event}",
                f"the smallest {event} order event",
                [order_event(event)],
                producer_input={"order_event": event, **LINEAGE_MINIMAL[event]},
            )
        )
        required, optional = ORDER_EVENT_FIELDS[event]
        for field in wire_fields:
            allowed = native_of.get(field, field) in required | optional
            needed = native_of.get(field, field) in required
            name = field.replace("_", "-")
            if not allowed:
                fact = order_event(event)
                _add_with_partners(fact, field)
                partners = [other for other in _PAIRED.get(field, ()) if other != field]
                covers = f"{event} carries no {field}"
                if partners:
                    covers += f" (added with {', '.join(partners)})"
                vectors.append(
                    _lineage_vector(
                        f"order-event-{event}-forbids-{name}",
                        covers,
                        [fact],
                        reject("schema_violation", "decode"),
                    )
                )
            if needed:
                fact = order_event(event)
                fact.pop(field)
                if field not in native_of:
                    fact.pop(_BASE_OF.get(field, ""), None)
                vectors.append(
                    _lineage_vector(
                        f"order-event-{event}-needs-{name}",
                        f"{event} needs its {field}",
                        [fact],
                        reject("schema_violation", "decode"),
                    )
                )
    return vectors


def _price_vectors() -> list[dict[str, Any]]:
    vectors = []
    for order_type, (limit, trigger, _, _) in ORDER_PRICE_RULES.items():
        prices = {
            "order_type": order_type,
            "limit_price": "60000" if limit != "absent" else None,
            "trigger_price": "59000" if trigger != "absent" else None,
        }
        vectors.append(
            _lineage_vector(
                f"order-price-{order_type}",
                f"a {order_type} order carries the prices its type has",
                [order_event("initialized", **prices)],
                producer_input=prices,
            )
        )
        for field, rule in (("limit_price", limit), ("trigger_price", trigger)):
            if rule == "optional":
                continue
            fact = order_event("initialized", **prices)
            if rule == "required":
                fact.pop(field)
                outcome = "needs"
            else:
                fact[field] = "60000"
                outcome = "forbids"
            vectors.append(
                _lineage_vector(
                    f"order-price-{order_type}-{outcome}-{field.replace('_', '-')}",
                    f"a {order_type} order {outcome} {field}",
                    [fact],
                    reject("schema_violation", "decode"),
                )
            )
    return vectors


ATTRIBUTION_ROWS: tuple[tuple[str, str, str, dict[str, Any]], ...] = (
    ("tagged", "order_tag", "entry", {"signal_id": LINEAGE_SAMPLE["signal_id"]}),
    (
        "derived",
        "derived",
        "entry",
        {"derived_signal_fact_id": LINEAGE_SAMPLE["derived_signal_fact_id"]},
    ),
    (
        "derived-protective",
        "derived",
        "protective_stop",
        {"unattributed_reason": "legacy_without_signal"},
    ),
    ("unattributed", "none", "flatten", {"unattributed_reason": "runner_shutdown_flatten"}),
)


def _attribution_vectors() -> list[dict[str, Any]]:
    vectors = []
    for row, source, purpose, links in ATTRIBUTION_ROWS:
        inputs = {
            "attribution_source": source,
            "order_purpose": purpose,
            "signal_id": None,
            **links,
        }
        built = order_event("initialized", **inputs)
        vectors.append(
            _lineage_vector(
                f"order-attribution-{row}",
                f"attribution {source} on a {purpose} order carries exactly its link",
                [built],
                producer_input={k: v for k, v in inputs.items() if v is not None},
            )
        )
        missing = dict(built)
        for link in links:
            missing.pop(link)
        vectors.append(
            _lineage_vector(
                f"order-attribution-{row}-without-link",
                f"attribution {source} without its link",
                [missing],
                reject("schema_violation", "decode"),
            )
        )
        extra_link = next(
            name
            for name in ("signal_id", "derived_signal_fact_id", "unattributed_reason")
            if name not in links
        )
        doubled = {**built, extra_link: LINEAGE_SAMPLE[extra_link]}
        vectors.append(
            _lineage_vector(
                f"order-attribution-{row}-with-another-link",
                f"attribution {source} with another link ({extra_link})",
                [doubled],
                reject("schema_violation", "decode"),
            )
        )
    wrong_reason = order_event(
        "initialized",
        attribution_source="derived",
        order_purpose="take_profit",
        signal_id=None,
        unattributed_reason="legacy_without_signal",
    )
    wrong_reason["unattributed_reason"] = "missing_signal_tag"
    vectors.append(
        _lineage_vector(
            "order-attribution-derived-protective-not-legacy",
            "a protective order under a derived signal is legacy_without_signal",
            [wrong_reason],
            reject("schema_violation", "decode"),
        )
    )
    unknown_purpose = order_event("initialized")
    unknown_purpose["order_purpose"] = "hedge"
    vectors.append(
        _lineage_vector(
            "order-purpose-unknown",
            "an order purpose outside the closed set",
            [unknown_purpose],
            reject("schema_violation", "decode"),
        )
    )
    unknown_relation = order_event("initialized")
    unknown_relation["execution_relation"] = "split"
    vectors.append(
        _lineage_vector(
            "order-relation-unknown",
            "an execution relation outside the closed set",
            [unknown_relation],
            reject("schema_violation", "decode"),
        )
    )
    closes = order_event("refused", closes_signal_id=LINEAGE_SAMPLE["closes_signal_id"])
    vectors.append(
        _lineage_vector(
            "order-refused-is-self-contained",
            "a refused order carries its own attribution, elements and reversal group",
            [closes],
            producer_input={
                "order_event": "refused",
                "closes_signal_id": closes["closes_signal_id"],
            },
        )
    )
    return vectors


def _request_vectors() -> list[dict[str, Any]]:
    vectors = []
    for vector_id, inputs in (
        (
            "order-request-known-price-only",
            {
                "requested_values_known": True,
                "requested_quantity": None,
                "quantity_multiplier": None,
                "requested_limit_price": "61000",
            },
        ),
        (
            "order-request-unknown",
            {
                "requested_values_known": False,
                "requested_quantity": None,
                "quantity_multiplier": None,
            },
        ),
    ):
        vectors.append(
            _lineage_vector(
                vector_id,
                "a refused amendment says which requested values it knows",
                [order_event("modify_rejected", **inputs)],
                producer_input={k: v for k, v in inputs.items() if v is not None},
            )
        )
    known_empty = order_event("modify_rejected", requested_values_known=False)
    known_empty["requested_values_known"] = True
    vectors.append(
        _lineage_vector(
            "order-request-known-without-values",
            "a known request names at least one requested value",
            [known_empty],
            reject("schema_violation", "decode"),
        )
    )
    unknown_with_value = order_event("modify_rejected", requested_values_known=False)
    unknown_with_value["requested_limit_price"] = "61000"
    vectors.append(
        _lineage_vector(
            "order-request-unknown-with-value",
            "an unknown request names no requested value",
            [unknown_with_value],
            reject("schema_violation", "decode"),
        )
    )
    multiplier_alone = order_event(
        "modify_rejected",
        requested_values_known=True,
        requested_quantity=None,
        quantity_multiplier=None,
        requested_limit_price="61000",
    )
    multiplier_alone["quantity_multiplier"] = "0.01"
    vectors.append(
        _lineage_vector(
            "order-request-multiplier-without-quantity",
            "a refused amendment carries quantity_multiplier only with requested_quantity",
            [multiplier_alone],
            reject("schema_violation", "decode"),
        )
    )
    return vectors


def _fee(voided: str | None, charged: str | None, currency: str = "USDT") -> dict[str, Any]:
    return {
        "commission_voided": voided,
        "commission_voided_currency": currency if voided is not None else None,
        "fill_commission": charged,
        "fill_commission_currency": "USDT" if charged is not None else None,
    }


VOID_FEES_ACCEPTED = (
    ("none", None, None),
    ("zero-on-no-charge", "0", None),
    ("charge-not-yet-reversed", None, "0.6"),
    ("part-of-charge", "0.3", "0.6"),
    ("part-of-rebate", "-0.1", "-0.2"),
    ("zero-on-zero-charge", "0", "0"),
    # 29 significant digits, more than a default 28-digit decimal context keeps.
    ("all-of-charge-29-digits", "1.0000000000000000000000000001", "1.0000000000000000000000000001"),
)
VOID_FEES_REFUSED = (
    ("something-on-no-charge", "0.1", None, "USDT"),
    ("other-currency", "0.3", "0.6", "USDC"),
    ("charge-as-rebate", "-0.3", "0.6", "USDT"),
    ("rebate-as-charge", "0.1", "-0.2", "USDT"),
    ("zero-on-charge", "0", "0.6", "USDT"),
    ("zero-on-rebate", "0", "-0.2", "USDT"),
    ("over-charge", "0.7", "0.6", "USDT"),
    ("over-rebate", "-0.3", "-0.2", "USDT"),
    # One unit in the 29th significant digit: an absolute value taken in a
    # 28-digit context rounds it away.
    (
        "over-charge-29-digits",
        "1.0000000000000000000000000002",
        "1.0000000000000000000000000001",
        "USDT",
    ),
    (
        "over-rebate-29-digits",
        "-1.0000000000000000000000000002",
        "-1.0000000000000000000000000001",
        "USDT",
    ),
)


def _void_vectors() -> list[dict[str, Any]]:
    vectors = []
    for case, voided, charged in VOID_FEES_ACCEPTED:
        fee = _fee(voided, charged)
        vectors.append(
            _lineage_vector(
                f"fill-void-commission-{case}",
                "a commission correction the engine takes, on both facts of one void",
                [order_event("fill_voided", **fee), correction(**fee)],
                producer_input={k: v for k, v in fee.items() if v is not None},
            )
        )
    for case, voided, charged, currency in VOID_FEES_REFUSED:
        fact = order_event("fill_voided")
        for name, value in _fee(voided, charged, currency).items():
            if value is not None:
                fact[name] = value
        vectors.append(
            _lineage_vector(
                f"fill-void-commission-{case}",
                "a commission correction the engine refuses",
                [fact],
                {**reject("invariant_violation", "decode"), **SCHEMA_COARSE},
            )
        )
    half = order_event("fill_voided", **_fee("0.3", "0.6"))
    half.pop("commission_voided_currency")
    vectors.append(
        _lineage_vector(
            "fill-void-commission-without-currency",
            "a commission amount without its currency",
            [half],
            reject("schema_violation", "decode"),
        )
    )
    zero = order_event("fill_voided")
    _wire(zero, "voided_quantity", "0")
    vectors.append(
        _lineage_vector(
            "fill-void-zero-quantity",
            "a void moves some quantity",
            [zero],
            reject("schema_violation", "decode"),
        )
    )
    left = order_event("fill_voided")
    left["order_status_after"] = "voided"
    vectors.append(
        _lineage_vector(
            "fill-void-voided-with-leaves",
            "a voided order has nothing left to fill",
            [left],
            reject("schema_violation", "decode"),
        )
    )
    filled = order_event("fill_voided")
    filled["order_status_after"] = "filled"
    vectors.append(
        _lineage_vector(
            "fill-void-ends-filled",
            "a void never leaves the order filled",
            [filled],
            reject("schema_violation", "decode"),
        )
    )
    synthetic = order_event(
        "fill_voided",
        voided_venue_trade_id="VOID-V-1",
        is_reopened=False,
        order_status_after="voided",
        leaves_quantity_after="0",
    )
    vectors.append(
        _lineage_vector(
            "fill-void-synthetic-trade",
            "a reconciliation void without a local fill is an order event",
            [synthetic],
            producer_input={"voided_venue_trade_id": "VOID-V-1"},
        )
    )
    synthetic_correction = correction()
    synthetic_correction["voided_venue_trade_id"] = "VOID-V-1"
    vectors.append(
        _lineage_vector(
            "fill-correction-synthetic-trade",
            "no signed fill exists under a synthetic void trade id (the runner also refuses "
            "it; whether a fill was signed is decided by the runner's signed-event ledger)",
            [synthetic_correction],
            reject("unknown_reference", "projection"),
        )
    )
    raw_position = correction()
    raw_position["position_id"] = "BTCUSDT-PERP.BINANCE-NETTING"
    vectors.append(
        _lineage_vector(
            "fill-correction-raw-position-id",
            "position_id names a lifecycle, not the engine's position slot",
            [raw_position],
            reject("schema_violation", "decode"),
        )
    )
    lifecycle = "a0000000-0000-5000-8000-000000000022"
    vectors.append(
        _lineage_vector(
            "fill-correction-with-position-lifecycle",
            "a correction that names its position lifecycle",
            [correction(position_id=lifecycle)],
            producer_input={"position_id": lifecycle},
        )
    )
    return vectors


def _quantity_vectors() -> list[dict[str, Any]]:
    vectors = [
        _lineage_vector(
            "order-quantity-times-multiplier",
            "base_quantity is the native quantity times the multiplier (100 x 0.01)",
            [order_event("initialized", quantity="100", quantity_multiplier="0.01")],
            producer_input={"quantity": "100", "quantity_multiplier": "0.01"},
        ),
        _lineage_vector(
            "order-quantity-fractional-multiplier",
            "a multiplier that is not a power of ten (37 x 1.3)",
            [order_event("initialized", quantity="37", quantity_multiplier="1.3")],
            producer_input={"quantity": "37", "quantity_multiplier": "1.3"},
        ),
    ]
    mismatch = order_event("initialized", quantity="37", quantity_multiplier="1.3")
    mismatch["base_quantity"] = "48"
    vectors.append(
        _lineage_vector(
            "order-quantity-base-differs",
            "a base quantity that is not native times multiplier",
            [mismatch],
            {**reject("invariant_violation", "decode"), **SCHEMA_COARSE},
        )
    )
    # 7000000000000000000000000001 x 1.3 is 9100000000000000000000000001.3, past the
    # decimal type; a 28-digit context rounds it to 9100000000000000000000000000,
    # which fits. The runner refuses to sign; a consumer must not accept the rounding.
    rounded = order_event("initialized", quantity="1", quantity_multiplier="1.3")
    rounded["quantity"] = "7000000000000000000000000001"
    rounded["base_quantity"] = "9100000000000000000000000000"
    vectors.append(
        _lineage_vector(
            "order-quantity-rounded-product",
            "a product rounded into range is not the exact product",
            [rounded],
            {**reject("invariant_violation", "decode"), **SCHEMA_COARSE},
        )
    )
    tiny = order_event("initialized", quantity="1", quantity_multiplier="0.1")
    tiny["quantity"] = "0." + "0" * 27 + "1"
    tiny["base_quantity"] = "0." + "0" * 28 + "1"
    vectors.append(
        _lineage_vector(
            "order-quantity-product-past-scale",
            "an exact product with 29 fractional digits",
            [tiny],
            reject("decimal_out_of_range", "decode"),
        )
    )
    return vectors


def _lineage_identifier_vectors() -> list[dict[str, Any]]:
    vectors = []
    for vector_id, instrument, accepted, extra in (
        ("lineage-instrument-127-bytes", "I" * 127, True, None),
        ("lineage-instrument-128-bytes", "I" * 128, True, None),
        ("lineage-instrument-129-bytes", "I" * 129, False, None),
        # 50 characters but 150 UTF-8 bytes: the schema counts characters.
        ("lineage-instrument-multibyte-over-bytes", "€" * 50, False, SCHEMA_COARSE),
    ):
        if accepted:
            vectors.append(
                _lineage_vector(
                    vector_id,
                    "instrument against the batch stream's bound of 128 UTF-8 bytes",
                    [order_event("fill_voided", instrument=instrument)],
                    producer_input={"instrument": instrument},
                )
            )
            continue
        fact = order_event("fill_voided")
        fact["instrument"] = instrument
        vectors.append(
            _lineage_vector(
                vector_id,
                "instrument against the batch stream's bound of 128 UTF-8 bytes",
                [fact],
                {**reject("schema_violation", "decode"), **(extra or {})},
            )
        )
    for vector_id, given in (
        ("lineage-uuid-upper-case-input", "C0000000-0000-4000-8000-0000000000AA"),
        ("lineage-uuid-braced-input", "{c0000000-0000-4000-8000-0000000000aa}"),
    ):
        vectors.append(
            _lineage_vector(
                vector_id,
                "a UUID given in another spelling is written lower case and hyphenated",
                [order_event("submitted", source_event_id=given)],
                producer_input={"source_event_id": given},
            )
        )
    for vector_id, written in (
        ("lineage-uuid-upper-case-wire", "C0000000-0000-4000-8000-0000000000AA"),
        ("lineage-uuid-version-zero-wire", "c0000000-0000-0000-8000-0000000000aa"),
        ("lineage-uuid-variant-wire", "c0000000-0000-4000-c000-0000000000aa"),
        ("lineage-uuid-nil-wire", "00000000-0000-0000-0000-000000000000"),
    ):
        fact = order_event("submitted")
        fact["source_event_id"] = written
        vectors.append(
            _lineage_vector(
                vector_id,
                "a UUID on the wire in a spelling the runner never writes",
                [fact],
                reject("schema_violation", "decode"),
            )
        )
    for vector_id, value, error_class in (
        ("lineage-decimal-scale-28", "0." + "0" * 27 + "1", None),
        ("lineage-decimal-scale-29", "0." + "0" * 28 + "1", "decimal_out_of_range"),
        ("lineage-decimal-negative", "-30", "schema_violation"),
        ("lineage-decimal-exponent", "1e-5", "non_canonical_decimal"),
        ("lineage-decimal-leading-zero", "030", "non_canonical_decimal"),
    ):
        if error_class is None:
            vectors.append(
                _lineage_vector(
                    vector_id,
                    "a fill void's quantity at the edge of the decimal type",
                    [order_event("fill_voided", voided_quantity=value, quantity_multiplier="1")],
                    producer_input={"voided_quantity": value, "quantity_multiplier": "1"},
                )
            )
            continue
        fact = order_event("fill_voided", quantity_multiplier="1")
        fact["voided_quantity"] = fact["voided_base_quantity"] = value
        vectors.append(
            _lineage_vector(
                vector_id,
                "a fill void's quantity in a spelling the runner never writes",
                [fact],
                reject(error_class, "decode"),
            )
        )
    return vectors


def _lineage_vectors() -> list[dict[str, Any]]:
    return [
        *_matrix_vectors(),
        *_price_vectors(),
        *_attribution_vectors(),
        *_request_vectors(),
        *_void_vectors(),
        *_quantity_vectors(),
        *_lineage_identifier_vectors(),
        *_undeclared_capability_vectors(),
    ]


def _undeclared_capability_vectors() -> list[dict[str, Any]]:
    """Each new kind under the canonical capability, which declares neither flag."""

    vectors = []
    for vector_id, fact, covers in (
        (
            "lineage-kinds-under-the-canonical-capability",
            order_event("submitted"),
            "an order event under a capability that does not declare order lineage",
        ),
        (
            "fill-correction-under-the-canonical-capability",
            correction(),
            "a fill correction under a capability that does not declare fill correction",
        ),
    ):
        batch = signed_batch(vector_id, [fact], emitted_at="2026-10-19T08:00:01Z")
        vectors.append(
            {
                "id": vector_id,
                "origin": "tolerance",
                "covers": [covers],
                "raw": raw(batch),
                "expected": reject("capability_mismatch", "admission"),
            }
        )
    return vectors


def capability_shape_vectors() -> list[dict[str, Any]]:
    """Every combination of the four optional capability flags, with the verdict
    both sides of the contract give it."""

    known = list(RUNNER_FACT_CAPABILITY_SHAPES)
    current_projectors, current_contracts = runner_fact_capability_shape(
        order_lineage=True, fill_correction=True, opening_release=True
    )
    flags = (
        ("terminal_valuation", "RunnerInstanceTerminalValuationFact.v1", "settlement"),
        ("valuation_checkpoint", "RunnerValuationCheckpointFact.v1", "reconciliation"),
        ("order_lineage", "RunnerOrderEventFact.v1", "reconciliation"),
        ("fill_correction", "RunnerFillCorrectionFact.v1", "settlement"),
        ("opening_release", "RunnerOpeningReleaseFact.v1", "risk"),
    )
    shapes = []
    for mask in range(32):
        declared = {flag: bool(mask & (1 << index)) for index, (flag, _, _) in enumerate(flags)}
        projectors = dict(current_projectors)
        contracts = {name: dict(contract) for name, contract in current_contracts.items()}
        for flag, kind, projector in flags:
            if not declared[flag]:
                projectors.pop(kind)
                contracts[projector].pop(flag)
        shapes.append(
            {
                "id": "capability-"
                + ("-".join(flag for flag, _, _ in flags if declared[flag]) or "none"),
                "declares": declared,
                "fact_kind_projectors": projectors,
                "runner_fact_contracts": contracts,
                "expected": "accept" if (projectors, contracts) in known else "reject",
            }
        )
    if sum(shape["expected"] == "accept" for shape in shapes) != len(known):
        raise RuntimeError("the capability shape vectors differ from the accepted shapes")
    return shapes


# Sequences: what a consumer's fold must make of several facts in order. Each
# step is one signed batch; its expectation is written here by hand, from the
# engine's rules, and never computed by the code under test.

SEQUENCE_FILL = "T-1"
SEQUENCE_KEYS = {
    "outcome": "accept, or reject when the consumer must not apply the step",
    "void_version": (
        "for a fill void: new (a version the engine takes), duplicate (the same "
        "event again) or regression (a version the engine refuses)"
    ),
    "order_state": "the order's coarse state after the step",
    "order_confirmed_base_quantity": "the order quantity no refused request overrides",
    "order_confirmed_limit_price": "the order's limit price, which no refused request overrides",
    "fill_effective_base_quantity": "the fill's quantity less its cumulative void",
    "commission_reversal_step": "the commission reversal this step adds, in its currency",
    "settled_fill_void_base_quantity_step": (
        "the base quantity a fill correction in this step removes from the settled fill its "
        "fill_id names: the change since the version last applied"
    ),
    "settled_commission_reversal_step": (
        "the reversal a fill correction in this step applies to that settled fill's "
        "commission, in its currency: the change since the version last applied"
    ),
    "flags": "integrity marks the consumer raises on the order",
}
SEQUENCE_SETTLED_FILL = "a0000000-0000-4000-8000-000000000011"


def _sequence_events() -> dict[str, Any]:
    """The building blocks the sequences share."""

    def at(second: int) -> str:
        return f"2026-10-19T08:00:{second:02d}Z"

    def initialized(**fields: Any) -> dict[str, Any]:
        return order_event(
            "initialized",
            source_event_id="b1000000-0000-4000-8000-000000000001",
            occurred_at=at(1),
            **fields,
        )

    def submitted() -> dict[str, Any]:
        return order_event(
            "submitted", source_event_id="b1000000-0000-4000-8000-000000000002", occurred_at=at(2)
        )

    def fill(fee: str = "0.6", quantity: str = "1") -> dict[str, Any]:
        return execution_fill(
            event_id=UUID("b2000000-0000-4000-8000-000000000003"),
            venue="BINANCE",
            venue_trade_id=SEQUENCE_FILL,
            client_order_id=LINEAGE_ORDER,
            venue_order_id="V-1",
            instrument="BTCUSDT-PERP.BINANCE",
            side="buy",
            quantity=quantity,
            price="60000",
            fee=fee,
            currency="USDT",
            occurred_at=at(3),
        )

    def settled_fill() -> list[dict[str, Any]]:
        """A fill as the runner signs it: execution, settlement fill and its fee."""

        return [
            fill(),
            settlement_fill(
                event_id=UUID("b2000000-0000-4000-8000-000000000005"),
                fill_id=SEQUENCE_SETTLED_FILL,
                order_type="limit",
                category="maker",
                price="60000",
                avg_fill_price="60000",
                currency="USDT",
                filled_at=at(3),
            ),
            settlement_fee(
                event_id=UUID("b2000000-0000-4000-8000-000000000006"),
                fill_id=SEQUENCE_SETTLED_FILL,
                amount="0.6",
                currency="USDT",
                assessed_at=at(3),
            ),
        ]

    def void(step: int, voided: str, **fields: Any) -> dict[str, Any]:
        given = {
            "voided_venue_trade_id": SEQUENCE_FILL,
            "correction_id": "C-1",
            "voided_quantity": voided,
            "is_reopened": True,
            "order_status_after": "partially_filled",
            "leaves_quantity_after": voided,
            "fill_commission": "0.6",
            "fill_commission_currency": "USDT",
            **fields,
        }
        return order_event(
            "fill_voided",
            source_event_id=f"b3000000-0000-4000-8000-00000000000{step}",
            occurred_at=at(10 + step),
            **given,
        )

    def corrected(step: int, voided: str, **fields: Any) -> list[dict[str, Any]]:
        """A fill void and its correction, signed together as the runner does when
        both flags are declared."""

        event = void(step, voided, **fields)
        pair = correction(
            fill_id=SEQUENCE_SETTLED_FILL,
            voided_quantity=voided,
            source_event_id=event["source_event_id"],
            occurred_at=event["occurred_at"],
            is_reopened=event["is_reopened"],
            **{
                name: event.get(name)
                for name in (
                    "commission_voided",
                    "commission_voided_currency",
                    "fill_commission",
                    "fill_commission_currency",
                )
            },
        )
        return [event, pair]

    return {
        "initialized": initialized,
        "submitted": submitted,
        "fill": fill,
        "settled_fill": settled_fill,
        "void": void,
        "corrected": corrected,
    }


def _sequence(
    sequence_id: str, covers: str, steps: list[tuple[list[dict[str, Any]], dict[str, Any]]]
) -> dict[str, Any]:
    signed = []
    next_seq = 1
    for index, (facts, expected) in enumerate(steps):
        batch = signed_batch(
            f"{sequence_id}-{index}",
            facts,
            emitted_at=f"2026-10-19T08:01:{index:02d}Z",
            source_seq_start=next_seq,
            auth=lineage_authority(),
        )
        next_seq += len(facts)
        signed.append({"raw": raw(batch), "expected": expected})
    return {"id": sequence_id, "covers": [covers], "steps": signed}


def runner_fact_sequences() -> list[dict[str, Any]]:
    e = _sequence_events()
    init, submit, fill, void = e["initialized"], e["submitted"], e["fill"], e["void"]
    settled_fill, corrected = e["settled_fill"], e["corrected"]
    opened = [
        ([init()], {"outcome": "accept", "order_state": "initialized"}),
        ([submit()], {"outcome": "accept", "order_state": "working"}),
        (
            [fill()],
            {"outcome": "accept", "order_state": "filled", "fill_effective_base_quantity": "1"},
        ),
    ]
    no_reversal = {"commission_reversal_step": {"amount": "0", "currency": "USDT"}}

    def reversal(amount: str) -> dict[str, Any]:
        return {"commission_reversal_step": {"amount": amount, "currency": "USDT"}}

    def applied(effective: str, state: str = "partially_filled") -> dict[str, Any]:
        return {
            "outcome": "accept",
            "void_version": "new",
            "order_state": state,
            "fill_effective_base_quantity": effective,
        }

    regression = {
        "outcome": "reject",
        "void_version": "regression",
        "flags": ["void_regression"],
    }
    first_void = void(1, "20")
    sequences = [
        _sequence(
            "void-grows",
            "one fill voided twice, the cumulative quantity growing",
            [
                *opened,
                ([first_void], {**applied("0.8"), **no_reversal}),
                ([void(2, "50")], {**applied("0.5"), **no_reversal}),
            ],
        ),
        _sequence(
            "void-commission-completed",
            "the same correction again, now with its commission: a new version",
            [
                *opened,
                ([first_void], {**applied("0.8"), **no_reversal}),
                (
                    [void(2, "20", commission_voided="0.12", commission_voided_currency="USDT")],
                    {**applied("0.8"), **reversal("0.12")},
                ),
            ],
        ),
        _sequence(
            "void-reopen-changed",
            "the same quantity with the reopen flag changed: a new version",
            [
                *opened,
                (
                    [
                        void(
                            1,
                            "20",
                            is_reopened=False,
                            order_status_after="voided",
                            leaves_quantity_after="0",
                        )
                    ],
                    {**applied("0.8", "voided"), **no_reversal},
                ),
                (
                    [void(2, "20", order_status_after="voided", leaves_quantity_after="0")],
                    {**applied("0.8", "voided"), **no_reversal},
                ),
            ],
        ),
        _sequence(
            "void-reopen-changed-before-voided",
            "the reopen flag changed on an order still open: a new version, and the reopened "
            "quantity can fill again",
            [
                opened[0],
                opened[1],
                (
                    [fill(fee="0.3", quantity="0.5")],
                    {
                        "outcome": "accept",
                        "order_state": "partially_filled",
                        "fill_effective_base_quantity": "0.5",
                    },
                ),
                (
                    [
                        void(
                            1,
                            "20",
                            is_reopened=False,
                            leaves_quantity_after="50",
                            fill_commission="0.3",
                        )
                    ],
                    {**applied("0.3"), **no_reversal},
                ),
                (
                    [void(2, "20", leaves_quantity_after="70", fill_commission="0.3")],
                    {**applied("0.3"), **no_reversal},
                ),
            ],
        ),
        _sequence(
            "void-redelivered",
            "the same fact delivered again is one fact",
            [
                *opened,
                ([first_void], {**applied("0.8"), **no_reversal}),
                (
                    [first_void],
                    {
                        "outcome": "accept",
                        "void_version": "duplicate",
                        "order_state": "partially_filled",
                        "fill_effective_base_quantity": "0.8",
                        **no_reversal,
                    },
                ),
            ],
        ),
        _sequence(
            "void-commission-shrinks",
            "a smaller cumulative commission reversal is refused",
            [
                *opened,
                (
                    [void(1, "20", commission_voided="0.12", commission_voided_currency="USDT")],
                    {**applied("0.8"), **reversal("0.12")},
                ),
                (
                    [void(2, "20", commission_voided="0.06", commission_voided_currency="USDT")],
                    {**regression, "fill_effective_base_quantity": "0.8"},
                ),
            ],
        ),
        _sequence(
            "void-commission-withdrawn",
            "with a charged fill, a reversal once given cannot become absent",
            [
                *opened,
                (
                    [void(1, "20", commission_voided="0.12", commission_voided_currency="USDT")],
                    {**applied("0.8"), **reversal("0.12")},
                ),
                ([void(2, "30")], {**regression, "fill_effective_base_quantity": "0.8"}),
            ],
        ),
        _sequence(
            "void-commission-absent-on-uncharged-fill",
            "with a fill that charged nothing, a zero reversal may later be absent",
            [
                opened[0],
                opened[1],
                (
                    [fill(fee="0")],
                    {
                        "outcome": "accept",
                        "order_state": "filled",
                        "fill_effective_base_quantity": "1",
                    },
                ),
                (
                    [
                        void(
                            1,
                            "20",
                            fill_commission=None,
                            fill_commission_currency=None,
                            commission_voided="0",
                            commission_voided_currency="USDT",
                        )
                    ],
                    {**applied("0.8"), **no_reversal},
                ),
                (
                    [void(2, "30", fill_commission=None, fill_commission_currency=None)],
                    {**applied("0.7"), **no_reversal},
                ),
            ],
        ),
        _sequence(
            "void-rebate",
            "a rebate is reversed with its own sign",
            [
                opened[0],
                opened[1],
                (
                    [fill(fee="-0.2")],
                    {
                        "outcome": "accept",
                        "order_state": "filled",
                        "fill_effective_base_quantity": "1",
                    },
                ),
                (
                    [
                        void(
                            1,
                            "20",
                            fill_commission="-0.2",
                            commission_voided="-0.04",
                            commission_voided_currency="USDT",
                        )
                    ],
                    {**applied("0.8"), **reversal("-0.04")},
                ),
                (
                    [
                        void(
                            2,
                            "50",
                            fill_commission="-0.2",
                            commission_voided="-0.1",
                            commission_voided_currency="USDT",
                        )
                    ],
                    {**applied("0.5"), **reversal("-0.06")},
                ),
            ],
        ),
        _sequence(
            "void-quantity-shrinks",
            "a smaller cumulative void quantity is refused",
            [
                *opened,
                ([void(1, "50")], {**applied("0.5"), **no_reversal}),
                ([void(2, "20")], {**regression, "fill_effective_base_quantity": "0.5"}),
            ],
        ),
        _sequence(
            "void-over-fill",
            "a void larger than its fill is refused",
            [
                *opened,
                (
                    [void(1, "120", leaves_quantity_after="100")],
                    {
                        "outcome": "reject",
                        "void_version": "regression",
                        "order_state": "filled",
                        "fill_effective_base_quantity": "1",
                        "flags": ["over_void"],
                    },
                ),
            ],
        ),
        _sequence(
            "void-without-local-fill",
            "a reconciliation void of what never filled ends the order, with no correction",
            [
                opened[0],
                opened[1],
                (
                    [
                        void(
                            1,
                            "100",
                            voided_venue_trade_id="VOID-V-1",
                            is_reopened=False,
                            order_status_after="voided",
                            leaves_quantity_after="0",
                            fill_commission=None,
                            fill_commission_currency=None,
                        )
                    ],
                    {"outcome": "accept", "void_version": "new", "order_state": "voided"},
                ),
            ],
        ),
    ]
    for case, fields, flag in (
        (
            "reopened",
            {
                "is_reopened": True,
                "order_status_after": "partially_filled",
                "leaves_quantity_after": "100",
            },
            "void_without_fill_reopened",
        ),
        (
            # Legal on its own (the reversal stays within the commission it names);
            # only the missing local fill makes any reversal wrong.
            "with-commission",
            {
                "commission_voided": "0.1",
                "commission_voided_currency": "USDT",
                "fill_commission": "0.6",
                "fill_commission_currency": "USDT",
            },
            "void_without_fill_commission",
        ),
        ("over-order", {"voided_quantity_override": "120"}, "over_void"),
    ):
        overrides = {
            "voided_venue_trade_id": "VOID-V-1",
            "is_reopened": False,
            "order_status_after": "voided",
            "leaves_quantity_after": "0",
            "fill_commission": None,
            "fill_commission_currency": None,
        }
        quantity = fields.pop("voided_quantity_override", "100")
        overrides.update(fields)
        fact = void(1, "100", **overrides)
        if quantity != "100":
            _wire(fact, "voided_quantity", quantity)
        sequences.append(
            _sequence(
                f"void-without-local-fill-{case}",
                "a void of what never filled cannot reopen, reverse commission or exceed the order",
                [
                    opened[0],
                    opened[1],
                    ([fact], {"outcome": "reject", "order_state": "working", "flags": [flag]}),
                ],
            )
        )
    sequences.extend(
        [
            _sequence(
                "refused-amendment-keeps-the-order",
                "an amendment the venue refused does not change the confirmed quantity",
                [
                    opened[0],
                    opened[1],
                    (
                        [
                            order_event(
                                "modify_rejected",
                                requested_values_known=True,
                                requested_quantity="50",
                                quantity_multiplier="0.01",
                                source_event_id="b4000000-0000-4000-8000-000000000001",
                            )
                        ],
                        {
                            "outcome": "accept",
                            "order_state": "working",
                            "order_confirmed_base_quantity": "1",
                        },
                    ),
                    (
                        [
                            execution_fill(
                                event_id=UUID("b2000000-0000-4000-8000-000000000004"),
                                venue="BINANCE",
                                venue_trade_id="T-2",
                                client_order_id=LINEAGE_ORDER,
                                venue_order_id="V-1",
                                instrument="BTCUSDT-PERP.BINANCE",
                                side="buy",
                                quantity="0.5",
                                price="60000",
                                fee="0.3",
                                currency="USDT",
                                occurred_at="2026-10-19T08:00:20Z",
                            )
                        ],
                        {
                            "outcome": "accept",
                            "order_state": "partially_filled",
                            "order_confirmed_base_quantity": "1",
                        },
                    ),
                ],
            ),
            _sequence(
                "refused-price-amendment",
                "a refused price-only amendment names no quantity and keeps the order's",
                [
                    opened[0],
                    opened[1],
                    (
                        [
                            order_event(
                                "modify_rejected",
                                requested_values_known=True,
                                requested_quantity=None,
                                quantity_multiplier=None,
                                requested_limit_price="61000",
                                source_event_id="b4000000-0000-4000-8000-000000000002",
                            )
                        ],
                        {
                            "outcome": "accept",
                            "order_state": "working",
                            "order_confirmed_base_quantity": "1",
                            "order_confirmed_limit_price": "60000",
                        },
                    ),
                ],
            ),
        ]
    )
    for order_type, prices, update, accepted in (
        ("limit", {"limit_price": "60000"}, {"trigger_price": "59000"}, False),
        ("market_to_limit", {"limit_price": None}, {"limit_price": "60500"}, True),
        ("market", {"limit_price": None}, {"limit_price": "60500"}, False),
    ):
        sequences.append(
            _sequence(
                f"update-prices-{order_type.replace('_', '-')}",
                "an update carries only the prices the order's type has",
                [
                    (
                        [init(order_type=order_type, **prices)],
                        {"outcome": "accept", "order_state": "initialized"},
                    ),
                    (
                        [
                            order_event(
                                "updated",
                                quantity="100",
                                quantity_multiplier="0.01",
                                source_event_id="b5000000-0000-4000-8000-000000000001",
                                **update,
                            )
                        ],
                        {
                            "outcome": "accept",
                            "order_state": "initialized",
                            "order_confirmed_base_quantity": "1",
                            "order_confirmed_limit_price": update["limit_price"],
                        }
                        if accepted
                        else {
                            "outcome": "reject",
                            "order_state": "initialized",
                            "flags": ["price_for_type"],
                        },
                    ),
                ],
            )
        )
    settled = [opened[0], opened[1]] + [
        (
            settled_fill(),
            {"outcome": "accept", "order_state": "filled", "fill_effective_base_quantity": "1"},
        )
    ]

    def settled_step(void_base: str, commission: str) -> dict[str, Any]:
        return {
            "settled_fill_void_base_quantity_step": void_base,
            "settled_commission_reversal_step": {"amount": commission, "currency": "USDT"},
        }

    completed = corrected(3, "50", commission_voided="0.3", commission_voided_currency="USDT")
    sequences.append(
        _sequence(
            "settled-fill-corrections",
            "a settled fill corrected again and again: each correction applies the change "
            "since the version last applied, and a correction delivered again applies nothing",
            [
                *settled,
                (
                    corrected(1, "20"),
                    {**applied("0.8"), **no_reversal, **settled_step("0.2", "0")},
                ),
                (
                    corrected(2, "50"),
                    {**applied("0.5"), **no_reversal, **settled_step("0.3", "0")},
                ),
                (
                    completed,
                    {**applied("0.5"), **reversal("0.3"), **settled_step("0", "0.3")},
                ),
                (
                    completed,
                    {
                        "outcome": "accept",
                        "void_version": "duplicate",
                        "order_state": "partially_filled",
                        "fill_effective_base_quantity": "0.5",
                        **no_reversal,
                        **settled_step("0", "0"),
                    },
                ),
            ],
        )
    )
    refused = {**regression, "fill_effective_base_quantity": "0.5", **settled_step("0", "0")}
    sequences.append(
        _sequence(
            "settled-fill-correction-regressions",
            "corrections of a settled fill the fold refuses apply nothing, and the next "
            "correction is measured from the version last applied",
            [
                *settled,
                (
                    corrected(1, "50", commission_voided="0.3", commission_voided_currency="USDT"),
                    {**applied("0.5"), **reversal("0.3"), **settled_step("0.5", "0.3")},
                ),
                (
                    corrected(2, "40", commission_voided="0.3", commission_voided_currency="USDT"),
                    refused,
                ),
                (
                    corrected(3, "50", commission_voided="0.2", commission_voided_currency="USDT"),
                    refused,
                ),
                (corrected(4, "60"), refused),
                (
                    corrected(5, "60", commission_voided="0.3", commission_voided_currency="USDT"),
                    {**applied("0.4"), **no_reversal, **settled_step("0.1", "0")},
                ),
            ],
        )
    )
    return sequences


def runner_fact_sequence_document() -> dict[str, Any]:
    contract_id, revision = RUNNER_FACT_CONTRACT
    return {
        "sequence_set_version": 1,
        "contract_id": contract_id,
        "contract_revision": revision,
        "stream": "every step is one signed batch on the lineage stream, in order",
        "expected_keys": SEQUENCE_KEYS,
        "fold_rules": [
            "a fill's versions are compared by voided quantity, commission reversal and "
            "reopen flag together; a fact delivered again is recognised by its event_id",
            "a version with a smaller cumulative void quantity, a smaller absolute "
            "commission reversal, or, for a charged fill, no reversal after one was given "
            "is not applied",
            "a refused amendment never overrides the confirmed quantity or prices",
            "the signed order_status_after decides the order's state after a void; an order "
            "already voided stays voided, whatever its reopen flag",
            "a fill correction applies to the settled fill its fill_id names the change since "
            "the version last applied; a version the fold refuses applies nothing, and the "
            "next version is measured from the one last applied",
        ],
        "test_only": True,
        "sequences": runner_fact_sequences(),
    }


def runner_fact_vector_document() -> dict[str, Any]:
    signer = identity()
    contract_id, revision = RUNNER_FACT_CONTRACT
    return {
        "vector_set_version": 1,
        "contract_id": contract_id,
        "contract_revision": revision,
        "canonicalization": "utf8-json-sort-keys-compact-v1",
        "digest": "sha256-hex",
        "error_classes": list(ERROR_CLASSES),
        "error_class_definitions": ERROR_CLASS_DEFINITIONS,
        "stages": STAGES,
        "schema_outcome": SCHEMA_OUTCOME,
        "test_only": True,
        "test_signing_seed_hex": TEST_SIGNING_SEED.hex(),
        "test_public_key_hex": signer.public_key_bytes.hex(),
        "test_key_id": signer.key_id,
        "vectors": runner_fact_vectors(),
        "capability_shapes": capability_shape_vectors(),
    }


def _tagged(value: Any) -> Any:
    """Decode the vectors' tagged input: {"$decimal": s} and {"$float": s}."""

    if isinstance(value, dict):
        if set(value) == {"$decimal"}:
            return Decimal(value["$decimal"])
        if set(value) == {"$float"}:
            return float(value["$float"])
        return {key: _tagged(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_tagged(item) for item in value]
    return value


STRATEGY_INPUTS: tuple[tuple[str, str, Any], ...] = (
    ("strategy-decimal-trailing-zero", "a decimal is normalised", {"price": {"$decimal": "1.50"}}),
    (
        "strategy-decimal-exponent",
        "an exponent decimal is written in plain notation",
        {"small": {"$decimal": "1E-8"}, "large": {"$decimal": "1E+2"}, "zero": {"$decimal": "-0"}},
    ),
    ("strategy-null-kept", "null members stay in the digest", {"a": None, "b": 1}),
    ("strategy-float-refused", "a binary float is refused", {"price": {"$float": "1.5"}}),
    (
        "strategy-key-order-unicode",
        "members sort by code point",
        {"b": 1, "a": 2, "aa": 3, "Z": 4, "é": 5, "😀": 6, "éa": 7},
    ),
    ("strategy-string-escapes", "string escaping", {"s": STRING_ESCAPES}),
)


def strategy_vector_document() -> dict[str, Any]:
    vectors = []
    for vector_id, covers, tagged in STRATEGY_INPUTS:
        vector: dict[str, Any] = {
            "id": vector_id,
            "origin": "producer-canonical",
            "covers": [covers],
            "input": tagged,
        }
        try:
            encoded = canonical_json_bytes(_tagged(tagged))
        except TypeError:
            vector["expected"] = {"outcome": "reject", "error_class": "binary_float"}
        else:
            vector["expected"] = {
                "outcome": "accept",
                "canonical_utf8": encoded.decode("utf-8"),
                "sha256": _sha256(encoded),
            }
        vectors.append(vector)
    contract_id, revision = STRATEGY_CANONICAL_CONTRACT
    return {
        "vector_set_version": 1,
        "contract_id": contract_id,
        "contract_revision": revision,
        "canonicalization": "sha256-canonical-json-v1",
        "input_tags": {
            "$decimal": "a decimal.Decimal built from the string",
            "$float": "a binary float built from the string",
        },
        "error_classes": ["binary_float"],
        "vectors": vectors,
    }


def build_assets() -> dict[Path, bytes]:
    assets: dict[Path, bytes] = {}
    documents: dict[Path, Callable[[], dict[str, Any]]] = {
        RUNNER_FACT_VECTORS_PATH: runner_fact_vector_document,
        RUNNER_FACT_SEQUENCES_PATH: runner_fact_sequence_document,
        STRATEGY_VECTORS_PATH: strategy_vector_document,
    }
    for path, build in documents.items():
        payload = _pretty(build())
        assets[path] = payload
        assets[path.with_name(path.name + ".sha256")] = _sidecar(path, payload)
    return assets


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    drift: list[str] = []
    for relative, payload in build_assets().items():
        path = ROOT / relative
        if args.check:
            if not path.is_file() or path.read_bytes() != payload:
                drift.append(str(relative))
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
    if drift:
        for relative in drift:
            print(f"conformance vectors differ: {relative}", file=sys.stderr)
        return 1
    print("conformance vectors are exact" if args.check else "generated conformance vectors")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
