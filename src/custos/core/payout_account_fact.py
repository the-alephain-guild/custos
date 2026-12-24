"""Signed payout-account flow facts: the ``payout_account_fact_batch.v1`` contract.

A payout observer is a process that belongs to no deployment. It holds its own
Ed25519 signing key and two venue read-only keys: one for a payout reserve
sub-account and one for the master account that pays beneficiaries out of money
moved in from that reserve. It reports, per observation window, every flow and
the balances of the reserve side, and on the master side only the flows inside
the collection boundary: transfers between the master and this reserve, the
master outflows recognised as payouts (tagged withdrawals, and untagged UID
transfers recognised by the intent payout amount the consumer supplies), their
fees, the synthetic refund of a failed or canceled payout withdrawal, and the
reversal refunds the consumer lists. It never reports a beneficiary, a master
balance or a flow outside that boundary; of the master balance it reports only
two booleans computed in process.

This module is the producer side of that contract: its constants, the published
JSON Schema, the window and batch builders, the signing preimage, the subject and
stream key, and the decode checks a consumer must also apply. It is not a
collector; reading the venue is a separate component.

The list the consumer hands the observer each window, what the observer
collects with it, is part of the same contract and is published here under the
companion id ``alephain.custos.payout_account_collection_list.v1``: the
reversal refunds to collect with the payouts they reverse, the intent
``payout_amount`` of each funding transfer whose payout is an untagged Pay
outflow, and the per-currency pass-through amounts with their cutoff C and the
idle cap of the master balance check. The consumer produces the list and the
observer decodes it as strictly as the consumer decodes a batch. The list is
not signed under this contract: the consumer's signed read interface carries
it. The revision tooling carries one schema per contract id, hence the second
id; both are revision 1 and change together.

The contract is a first revision and is expected to change. Several fields
depend on live venue verifications that have not run yet (``T2`` to ``T8``: how
transfer identifiers match across the two sides, whether a withdrawal's balance
effect is taken at apply or completion time, how a failed withdrawal is
refunded, what a Pay record carries, how accounts are identified, and what the
read-only keys can read). No field waits on a decision any more.
``PENDING_VERIFICATION`` lists every such field with the question it waits on;
the schema descriptions say the same per field. A verification that changes a
pattern, an enum or a rule raises the contract revision.

Known limitations of revision 1:

- A window carries at most ``MAX_FLOWS_PER_WINDOW`` (2000) flows, and a reattest
  batch carries exactly one window, so a reattest across a long revoked span
  that has more flows than that cannot be reported in one window yet.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from functools import cache, lru_cache
from types import MappingProxyType
from typing import Any, Final
from uuid import UUID

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from jsonschema import Draft202012Validator, validators
from jsonschema.exceptions import ValidationError, best_match

from custos.core.utc_time import render_utc

CONTRACT_ID: Final = "alephain.custos.payout_account_fact_batch.v1"
# Raised only when the wire shape or the meaning of a field changes; a change to
# descriptive text alone keeps the revision.
CONTRACT_REVISION: Final = 1
SCHEMA_VERSION: Final = 1
SIGNING_DOMAIN: Final = b"CRUCIBLE-PAYOUT-ACCOUNT-FACT-BATCH-V1\0"
CANONICALIZATION: Final = "utf8-json-sort-keys-compact-v1"
SIGNATURE_RULE: Final = "ed25519 verify_strict over DOMAIN || canonical_json(header)"
SUBJECT_TEMPLATE: Final = "crucible.payout_account.fact.v1.{tenant_id}.{trading_mode}"
STREAM_KEY_FIELDS: Final = ("tenant_id", "trading_mode", "account_id", "key_id")
SIGNING_HEADER_FIELDS: Final[tuple[str, ...]] = (
    "schema_version",
    "batch_id",
    "batch_kind",
    "tenant_id",
    "trading_mode",
    "test_marker",
    "evidence_source",
    "account_id",
    "venue",
    "payout_sub_account",
    "payout_master_account",
    "observer_id",
    "key_id",
    "reserve_read_key_fp",
    "master_read_key_fp",
    "emitted_at",
    "source_seq_start",
    "source_seq_end",
    "payload_digest",
)
SIGNING_EXCLUDED_FIELDS: Final = ("facts", "signature")
WINDOW_FACT_KIND: Final = "payout_account_ledger_window"
MAX_WINDOWS_PER_BATCH: Final = 16
MAX_FLOWS_PER_WINDOW: Final = 2000
# Revision 1 names one venue: the flow kinds and identifier formats are that
# venue's. Another venue is a new revision.
VENUE: Final = "binance"

BATCH_KINDS: Final = ("regular", "reattest", "rebaseline")
TRADING_MODES: Final = ("live", "sandbox", "testnet")
EVIDENCE_SOURCES: Final = ("venue_api", "recorded")
SIDES: Final = ("reserve", "master")
VENUE_STATUSES: Final = ("pending", "succeeded", "failed", "canceled", "rejected")
TERMINAL_STATUSES: Final = frozenset(VENUE_STATUSES[1:])
UNPAID_TERMINAL_STATUSES: Final = frozenset({"failed", "canceled", "rejected"})
REFUND_SOURCES: Final = ("matches", "differs", "unknown")
KEY_ROLES: Final = ("reserve_read", "master_read")
KEY_CHECK_OUTCOMES: Final = ("conforming", "nonconforming", "unavailable")
INCOMPLETE_REASONS: Final = (
    "history_out_of_range",
    "key_check_unavailable",
    "key_nonconforming",
    "venue_read_failed",
)
BALANCE_CHECK_STATUSES: Final = ("evaluated", "unknown", "not_configured")
# The members of the venue's key-restriction answer every check must carry. The
# answer is reported as the venue returned it, so it may carry more members.
REQUIRED_RESTRICTION_FLAGS: Final = (
    "enableFutures",
    "enableInternalTransfer",
    "enableReading",
    "enableSpotAndMarginTrading",
    "enableWithdrawals",
    "ipRestrict",
    "permitsUniversalTransfer",
)
# The only boolean members a read-only key may have set; every other boolean
# member of the answer must be false.
PERMITTED_TRUE_FLAGS: Final = frozenset({"enableReading", "ipRestrict"})

# Identifier sources: the venue record a flow comes from, and its cash_flow_id.
_VENUE_ID = r"[A-Za-z0-9_-]{1,64}"
ID_SOURCE_PATTERNS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "sub_transfer": rf"^binance:sub_transfer:{_VENUE_ID}$",
        "withdraw": rf"^binance:withdraw:{_VENUE_ID}$",
        "withdraw_refund": rf"^binance:withdraw:{_VENUE_ID}:refund$",
        "pay": rf"^binance:pay:{_VENUE_ID}$",
        "deposit": rf"^binance:deposit:{_VENUE_ID}$",
        "other": rf"^binance:[a-z][a-z0-9_]{{0,31}}:{_VENUE_ID}$",
    }
)
RESERVED_VENUE_TYPES: Final = frozenset({"sub_transfer", "withdraw", "pay", "deposit"})
ID_SOURCE_STATUSES: Final[Mapping[str, tuple[str, ...]]] = MappingProxyType(
    {
        "sub_transfer": ("pending", "succeeded", "failed"),
        "withdraw": ("pending", "succeeded", "failed", "canceled", "rejected"),
        "withdraw_refund": ("succeeded",),
        "pay": VENUE_STATUSES,
        "deposit": ("pending", "succeeded", "failed", "rejected"),
        "other": ("pending", "succeeded", "failed"),
    }
)
ADDRESS_FIELDS: Final = ("external_reference", "network", "memo_present")
ADDRESS_ID_SOURCES: Final = frozenset({"withdraw", "deposit"})


@dataclass(frozen=True, slots=True)
class FlowKindRule:
    """What one (side, kind) pair carries."""

    side: str
    kind: str
    id_sources: tuple[str, ...]
    extra_fields: tuple[str, ...]
    description: str


FLOW_KIND_RULES: Final[tuple[FlowKindRule, ...]] = (
    FlowKindRule(
        "reserve",
        "funding_out",
        ("sub_transfer",),
        (),
        "a transfer from the reserve sub-account to its own master account",
    ),
    FlowKindRule(
        "reserve",
        "return_in",
        ("sub_transfer",),
        (),
        "a transfer from the own master account into the reserve sub-account",
    ),
    FlowKindRule(
        "reserve",
        "sub_account_transfer_out",
        ("sub_transfer",),
        (),
        "a transfer from the reserve to another sub-account of the same master; the "
        "counterparty is not reported",
    ),
    FlowKindRule(
        "reserve",
        "sub_account_transfer_in",
        ("sub_transfer",),
        (),
        "a transfer into the reserve from another sub-account of the same master; the "
        "counterparty is not reported",
    ),
    FlowKindRule(
        "reserve",
        "withdrawal",
        ("withdraw",),
        ADDRESS_FIELDS,
        "a withdrawal from the reserve; a sub-account is not expected to withdraw, so the "
        "row is an unclaimed outflow",
    ),
    FlowKindRule(
        "reserve",
        "uid_transfer_out",
        ("pay",),
        (),
        "a Pay outflow from the reserve; not expected, reported as an unclaimed outflow",
    ),
    FlowKindRule("reserve", "uid_transfer_in", ("pay",), (), "a Pay inflow to the reserve"),
    FlowKindRule("reserve", "deposit", ("deposit",), ADDRESS_FIELDS, "a deposit to the reserve"),
    FlowKindRule(
        "reserve",
        "withdrawal_refund",
        ("withdraw_refund",),
        (),
        "the synthetic credit of a failed, canceled or rejected reserve withdrawal",
    ),
    FlowKindRule(
        "reserve",
        "other_in",
        ("other",),
        ("venue_type",),
        "any other balance increase of the reserve, with the venue record type it came from",
    ),
    FlowKindRule(
        "reserve",
        "other_out",
        ("other",),
        ("venue_type",),
        "any other balance decrease of the reserve, with the venue record type it came from",
    ),
    FlowKindRule(
        "master",
        "funding_in",
        ("sub_transfer",),
        ("evidence_side",),
        "a transfer from this reserve into the master account",
    ),
    FlowKindRule(
        "master",
        "return_out",
        ("sub_transfer",),
        ("evidence_side",),
        "a transfer from the master account into this reserve",
    ),
    FlowKindRule(
        "master",
        "payout_withdrawal",
        ("withdraw",),
        (*ADDRESS_FIELDS, "payout_tag"),
        "a master withdrawal carrying this tenant's payout tag",
    ),
    FlowKindRule(
        "master",
        "payout_uid_transfer",
        ("pay",),
        ("funding_cash_flow_id",),
        "an untagged master Pay outflow recognised as a payout: the first one after the "
        "named funding transfer, in its currency, whose amount equals the intent payout "
        "amount the collection list names for that transfer",
    ),
    FlowKindRule(
        "master",
        "withdrawal_refund",
        ("withdraw_refund",),
        (),
        "the synthetic credit of a failed, canceled or rejected payout withdrawal",
    ),
    FlowKindRule(
        "master",
        "reversal_refund_in",
        ("deposit", "pay"),
        ("reversed_cash_flow_id", "refund_source"),
        "a master inflow the collection list names as the refund of a reversed payout",
    ),
)
FLOW_KINDS: Final[Mapping[str, tuple[str, ...]]] = MappingProxyType(
    {side: tuple(rule.kind for rule in FLOW_KIND_RULES if rule.side == side) for side in SIDES}
)
_RULES: Final = {(rule.side, rule.kind): rule for rule in FLOW_KIND_RULES}

# Fields whose format or meaning waits on a venue verification, on alignment
# with the payout service or on venue documentation.
# The consumer may rely on the shape today; a verification that changes it raises
# the contract revision.
PENDING_VERIFICATION: Final[tuple[Mapping[str, str], ...]] = tuple(
    MappingProxyType(entry)
    for entry in (
        {
            "field": "flows[].cash_flow_id (binance:sub_transfer:)",
            "waits_on": "T2",
            "question": "whether the transfer call's txnId equals the tranId both transfer "
            "histories show, and whether the master history lists a transfer the "
            "sub-account started; the same id on both sides is assumed",
        },
        {
            "field": "flows[].evidence_side",
            "waits_on": "T2",
            "question": "whether the master transfer history lists reserve transfers at all; "
            "if not, master rows are substituted from the reserve row",
        },
        {
            "field": "flows[].cash_flow_id (binance:withdraw:)",
            "waits_on": "T3",
            "question": "whether the withdrawal id stays the same through status changes",
        },
        {
            "field": "flows[].payout_tag",
            "waits_on": "T3",
            "question": "the length and character set the venue accepts for withdrawOrderId, "
            "and whether it can be queried by it",
        },
        {
            "field": "flows[].balance_effective_at",
            "waits_on": "T3",
            "question": "for a withdrawal, applyTime or completeTime, depending on whether "
            "the balance total includes amounts being withdrawn; for a transfer, whether "
            "the balance moves while it is pending (T2)",
        },
        {
            "field": "flows[].amount and fee of withdrawal_refund",
            "waits_on": "T4",
            "question": "whether a failed or canceled withdrawal refunds its fee, whether "
            "the venue writes a refund record, and which status a chain failure has",
        },
        {
            "field": "flows[].cash_flow_id (binance:pay:) and venue_status of Pay rows",
            "waits_on": "T5",
            "question": "whether transactionId is stable, whether the history lists only "
            "completed transfers, and whether a C2C transfer has a fee",
        },
        {
            "field": "flows[].refund_source",
            "waits_on": "T5, T6",
            "question": "whether a Pay refund's payer equals the payout's receiver (T5), and "
            "whether a deposit's sourceAddress can decide a chain refund's source (T6); "
            "until then a deposit refund is reported as unknown",
        },
        {
            "field": "flows[].cash_flow_id (binance:deposit:)",
            "waits_on": "T6",
            "question": "the deposit id a refund by deposit carries",
        },
        {
            "field": "payout_sub_account, payout_master_account",
            "waits_on": "T6",
            "question": "whether the venue identifies the accounts by email or by UID, and "
            "which form the existing account registrations use",
        },
        {
            "field": "reserve.opening_balances, reserve.closing_balances",
            "waits_on": "T2, T8",
            "question": "the reserve keeps one wallet, assumed to be spot because the "
            "transfer to the master leaves from it; T8 confirms the read-only key reads it",
        },
        {
            "field": "key_checks[].restrictions",
            "waits_on": "T8",
            "question": "the members the key-restriction answer actually returns",
        },
        {
            "field": "flows[] of kind payout_uid_transfer",
            "waits_on": "T5",
            "question": "UID payouts are paid by hand by the cashier; T5 must pass before "
            "such a payout is paid",
        },
        {
            "field": "flows[].network",
            "waits_on": "alignment",
            "question": "the network and currency code table shared with the payout service",
        },
        {
            "field": "flows[].venue_status of deposit rows",
            "waits_on": "documentation",
            "question": "how the venue's deposit statuses map to the five venue_status values; "
            "the mapping is not fixed yet",
        },
    )
)

_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
# The shortest of no, three or six fractional digits, as the consumer writes it back.
_TIMESTAMP = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.(?!000)[0-9]{3}|\.[0-9]{3}(?!000)[0-9]{3})?Z$"
)
_KEY_ID = re.compile(r"^ed25519-[0-9a-f]{32}$")
_MAX_MANTISSA: Final = 2**96 - 1
# Sequence numbers are stored by the consumer as a signed 64-bit integer.
MAX_SEQ: Final = 2**63 - 1
_MAX_SCALE: Final = 28
_ED25519_ORDER: Final = 2**252 + 27742317777372353535851937790883648493


class PayoutAccountFactContractError(ValueError):
    """A value the contract refuses, with the class and stage a consumer reports."""

    def __init__(self, error_class: str, message: str, *, stage: str = "decode") -> None:
        super().__init__(message)
        self.error_class = error_class
        self.stage = stage


def canonical_json_bytes(value: Any) -> bytes:
    """Encode ``value`` as utf8-json-sort-keys-compact-v1."""

    try:
        return json.dumps(
            value, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise PayoutAccountFactContractError(
            "schema_violation", f"value is not canonical JSON: {exc}"
        ) from exc


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---- decimals ---------------------------------------------------------------


def render_decimal(value: Decimal) -> str:
    """Write a finite decimal in its one canonical spelling."""

    if not isinstance(value, Decimal) or not value.is_finite():
        raise PayoutAccountFactContractError("schema_violation", "a decimal must be finite")
    if value.is_zero():
        return "0"
    # The range check comes first: formatting a huge exponent would build a
    # string with that many digits.
    _check_decimal_range(value, str(value))
    rendered = format(value, "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return rendered


def _check_decimal_range(value: Decimal, text: str) -> None:
    # Integer arithmetic only: Decimal.normalize() rounds to the context
    # precision and would misjudge, or silently change, a 29-digit mantissa.
    _, digits, exponent = value.as_tuple()
    assert isinstance(exponent, int)
    mantissa = int("".join(map(str, digits)) or "0")
    # Zero is in range at any exponent. Settling it here keeps the loop below
    # bounded by the number of digits, whatever exponent a batch carries.
    if mantissa == 0:
        return
    while exponent < 0 and mantissa % 10 == 0:
        mantissa //= 10
        exponent += 1
    # 10**29 already exceeds 2**96 - 1, so a larger exponent needs no power.
    if exponent > 29:
        raise PayoutAccountFactContractError(
            "decimal_out_of_range", f"decimal {text!r} exceeds scale 28 or mantissa 2**96 - 1"
        )
    if exponent > 0:
        mantissa *= 10**exponent
    scale = -min(exponent, 0)
    if scale > _MAX_SCALE or mantissa > _MAX_MANTISSA:
        raise PayoutAccountFactContractError(
            "decimal_out_of_range", f"decimal {text!r} exceeds scale 28 or mantissa 2**96 - 1"
        )


def check_decimal(text: object, path: str, *, positive: bool) -> Decimal:
    """Read a decimal string, refusing every spelling but the canonical one."""

    if not isinstance(text, str):
        raise PayoutAccountFactContractError("schema_violation", f"{path} must be a string")
    try:
        value = Decimal(text)
    except InvalidOperation as exc:
        raise PayoutAccountFactContractError(
            "schema_violation", f"{path} is not a decimal"
        ) from exc
    if not value.is_finite():
        raise PayoutAccountFactContractError("schema_violation", f"{path} is not finite")
    if value < 0 or (positive and value == 0):
        raise PayoutAccountFactContractError(
            "schema_violation", f"{path} must be {'positive' if positive else 'non-negative'}"
        )
    _check_decimal_range(value, text)
    if render_decimal(value) != text:
        raise PayoutAccountFactContractError(
            "non_canonical_decimal", f"{path} is not written in its canonical spelling"
        )
    return value


# ---- timestamps -------------------------------------------------------------


def render_timestamp(value: datetime) -> str:
    """Render a UTC instant at microsecond precision, as the consumer writes it back."""

    if value.tzinfo is None or value.utcoffset() is None:
        raise PayoutAccountFactContractError("schema_violation", "a timestamp must be aware")
    return render_utc(value)


def parse_timestamp(text: object, path: str) -> datetime:
    if not isinstance(text, str) or _TIMESTAMP.fullmatch(text) is None:
        raise PayoutAccountFactContractError(
            "schema_violation", f"{path} must be a UTC timestamp with Z"
        )
    try:
        value = datetime.fromisoformat(text[:-1] + "+00:00")
    except ValueError as exc:
        raise PayoutAccountFactContractError(
            "schema_violation", f"{path} is not a valid instant"
        ) from exc
    if render_utc(value) != text:
        raise PayoutAccountFactContractError(
            "schema_violation", f"{path} is not in its shortest fraction spelling"
        )
    return value.astimezone(UTC)


# ---- subject, stream key, digests -------------------------------------------


def payout_account_fact_subject(tenant_id: str, trading_mode: str) -> str:
    return SUBJECT_TEMPLATE.format(tenant_id=tenant_id, trading_mode=trading_mode)


def payout_account_fact_stream_key(batch: Mapping[str, Any]) -> str:
    """``tenant:mode:account_id:key_id``; every batch kind of one key shares the stream."""

    return ":".join(str(batch[field]) for field in STREAM_KEY_FIELDS)


def side_content_digest(flows: Sequence[Mapping[str, Any]], side: str) -> str:
    """sha256 of the canonical JSON array of one side's rows, in fact order."""

    return _sha256(canonical_json_bytes([row for row in flows if row["side"] == side]))


def payload_digest(facts: Sequence[Mapping[str, Any]]) -> str:
    return _sha256(canonical_json_bytes(list(facts)))


def key_restrictions_conform(restrictions: Mapping[str, Any]) -> bool:
    """A read-only key: reading and IP restriction on, every other switch off."""

    for flag in REQUIRED_RESTRICTION_FLAGS:
        if not isinstance(restrictions.get(flag), bool):
            return False
    for name, value in restrictions.items():
        if isinstance(value, bool) and value != (name in PERMITTED_TRUE_FLAGS):
            return False
    return all(restrictions[flag] for flag in PERMITTED_TRUE_FLAGS)


def key_fingerprint(key_identifier: str) -> str:
    """The registered fingerprint of a venue key: sha256 of its identifier, never the secret."""

    return _sha256(key_identifier.encode("utf-8"))


# ---- producer builders ------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PayoutAccountFlow:
    """One flow as the collector hands it over, before window placement."""

    side: str
    kind: str
    cash_flow_id: str
    amount: Decimal
    currency: str
    fee: Decimal
    fee_currency: str
    balance_effective_at: datetime
    venue_status: str
    external_reference: str | None = None
    network: str | None = None
    memo_present: bool | None = None
    payout_tag: str | None = None
    funding_cash_flow_id: str | None = None
    reversed_cash_flow_id: str | None = None
    refund_source: str | None = None
    venue_type: str | None = None
    evidence_side: str | None = None

    def wire(self, coverage_from: datetime) -> dict[str, Any]:
        rule = _RULES.get((self.side, self.kind))
        if rule is None:
            raise PayoutAccountFactContractError(
                "schema_violation", f"no flow kind {self.kind!r} on side {self.side!r}"
            )
        source = _id_source(rule, self.cash_flow_id, "flow")
        row: dict[str, Any] = {
            "side": self.side,
            "kind": self.kind,
            "cash_flow_id": self.cash_flow_id,
            "amount": render_decimal(self.amount),
            "currency": self.currency,
            "fee": render_decimal(self.fee),
            "fee_currency": self.fee_currency,
            "balance_effective_at": render_timestamp(self.balance_effective_at),
            "venue_status": self.venue_status,
            "late": self.balance_effective_at < coverage_from,
        }
        for name in _row_extra_fields(rule, source):
            row[name] = getattr(self, name)
        return row


def _row_extra_fields(rule: FlowKindRule, source: str) -> tuple[str, ...]:
    fields = list(rule.extra_fields)
    if rule.kind == "reversal_refund_in" and source in ADDRESS_ID_SOURCES:
        fields = [*ADDRESS_FIELDS, *fields]
    return tuple(fields)


def _id_source(rule: FlowKindRule, cash_flow_id: object, path: str) -> str:
    if isinstance(cash_flow_id, str):
        for source in rule.id_sources:
            if re.fullmatch(ID_SOURCE_PATTERNS[source], cash_flow_id):
                return source
    raise PayoutAccountFactContractError(
        "schema_violation", f"{path}.cash_flow_id does not fit kind {rule.kind!r}"
    )


def _balances(values: Mapping[str, Decimal] | None) -> list[dict[str, str]] | None:
    if values is None:
        return None
    return [
        {"currency": currency, "amount": render_decimal(values[currency])}
        for currency in sorted(values)
    ]


@dataclass(frozen=True, slots=True)
class KeyCheck:
    role: str
    key_fp: str
    checked_at: datetime
    restrictions: Mapping[str, bool | int] | None

    def wire(self) -> dict[str, Any]:
        if self.restrictions is None:
            outcome = "unavailable"
            restrictions = None
        else:
            restrictions = dict(sorted(self.restrictions.items()))
            outcome = "conforming" if key_restrictions_conform(restrictions) else "nonconforming"
        return {
            "role": self.role,
            "key_fp": self.key_fp,
            "checked_at": render_timestamp(self.checked_at),
            "outcome": outcome,
            "restrictions": restrictions,
        }


@dataclass(frozen=True, slots=True)
class MasterBalanceCheck:
    """The in-process comparison of the master's payout wallet at observed_through.

    Only booleans leave the observer: never the balance, never a difference.
    ``unknown`` is what an observer that lost its in-memory reading reports.
    """

    status: str = "not_configured"
    pass_through_cutoff: datetime | None = None
    balance_not_below_pass_through: bool | None = None
    balance_within_idle_cap: bool | None = None
    idle_cap: Decimal | None = None

    def wire(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "pass_through_cutoff": (
                None
                if self.pass_through_cutoff is None
                else render_timestamp(self.pass_through_cutoff)
            ),
            "balance_not_below_pass_through": self.balance_not_below_pass_through,
            "balance_within_idle_cap": self.balance_within_idle_cap,
            "idle_cap": None if self.idle_cap is None else render_decimal(self.idle_cap),
        }


def ledger_window_fact(
    *,
    fact_id: UUID,
    coverage_from: datetime,
    observed_through: datetime,
    flows: Iterable[PayoutAccountFlow],
    key_checks: tuple[KeyCheck, KeyCheck],
    reserve_opening_balances: Mapping[str, Decimal] | None,
    reserve_closing_balances: Mapping[str, Decimal] | None,
    reserve_other_wallets_zero: bool | None,
    reserve_watermark: datetime | None,
    master_watermark: datetime | None,
    reserve_incomplete_reasons: Iterable[str] = (),
    master_incomplete_reasons: Iterable[str] = (),
    master_balance_check: MasterBalanceCheck = MasterBalanceCheck(),
) -> dict[str, Any]:
    """Build one window fact without its ``seq``; the batch numbers it.

    Rows are placed reserve first, each side ordered by balance_effective_at and
    cash_flow_id; late flags, counts and content digests are derived here, so a
    producer cannot write them inconsistently.
    """

    rows = sorted(
        (flow.wire(coverage_from) for flow in flows),
        key=lambda row: (
            SIDES.index(row["side"]),
            parse_timestamp(row["balance_effective_at"], "flow"),
            row["cash_flow_id"],
        ),
    )
    checks = [check.wire() for check in key_checks]
    reserve_reasons = set(reserve_incomplete_reasons)
    master_reasons = set(master_incomplete_reasons)
    for check, reasons in zip(checks, (reserve_reasons, master_reasons), strict=True):
        if check["outcome"] == "nonconforming":
            reasons.add("key_nonconforming")
        elif check["outcome"] == "unavailable":
            reasons.add("key_check_unavailable")

    def side_manifest(side: str, reasons: set[str], watermark: datetime | None) -> dict[str, Any]:
        return {
            "cash_flows_complete": not reasons,
            "incomplete_reasons": sorted(reasons),
            "flows_count": sum(1 for row in rows if row["side"] == side),
            "watermark": None if watermark is None else render_timestamp(watermark),
            "content_digest": side_content_digest(rows, side),
        }

    return {
        "kind": WINDOW_FACT_KIND,
        "fact_id": str(fact_id),
        "coverage_from": render_timestamp(coverage_from),
        "observed_through": render_timestamp(observed_through),
        "reserve": {
            **side_manifest("reserve", reserve_reasons, reserve_watermark),
            "opening_balances": _balances(reserve_opening_balances),
            "closing_balances": _balances(reserve_closing_balances),
            "other_wallets_zero": reserve_other_wallets_zero,
        },
        "master": {
            **side_manifest("master", master_reasons, master_watermark),
            "balance_check": master_balance_check.wire(),
        },
        "key_checks": checks,
        "flows": rows,
    }


@dataclass(frozen=True, slots=True)
class PayoutAccountBatchScope:
    """The registered identity a batch is signed under."""

    tenant_id: str
    trading_mode: str
    account_id: UUID
    payout_sub_account: str
    payout_master_account: str
    observer_id: UUID
    reserve_read_key_fp: str
    master_read_key_fp: str
    venue: str = VENUE

    @property
    def test_marker(self) -> bool:
        return self.trading_mode != "live"


class PayoutObserverIdentity:
    """The observer's Ed25519 signing key; its key_id names the public key."""

    def __init__(self, private_key: Ed25519PrivateKey) -> None:
        self._private_key = private_key
        self.key_id = f"ed25519-{_sha256(self.public_key_bytes)[:32]}"

    @classmethod
    def from_private_bytes(cls, private_bytes: bytes) -> PayoutObserverIdentity:
        if len(private_bytes) != 32:
            raise ValueError("an Ed25519 private key has 32 bytes")
        return cls(Ed25519PrivateKey.from_private_bytes(private_bytes))

    @property
    def public_key_bytes(self) -> bytes:
        return self._private_key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
        )

    def sign_header(self, header: Mapping[str, Any]) -> str:
        signature = self._private_key.sign(SIGNING_DOMAIN + canonical_json_bytes(dict(header)))
        return base64.urlsafe_b64encode(signature).rstrip(b"=").decode("ascii")


def signed_payout_account_fact_batch(
    *,
    identity: PayoutObserverIdentity,
    scope: PayoutAccountBatchScope,
    batch_id: UUID,
    batch_kind: str,
    evidence_source: str,
    emitted_at: datetime,
    source_seq_start: int,
    facts: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Number, digest and sign window facts; the result passes every decode check."""

    sequenced = [{**fact, "seq": source_seq_start + offset} for offset, fact in enumerate(facts)]
    header = {
        "schema_version": SCHEMA_VERSION,
        "batch_id": str(batch_id),
        "batch_kind": batch_kind,
        "tenant_id": scope.tenant_id,
        "trading_mode": scope.trading_mode,
        "test_marker": scope.test_marker,
        "evidence_source": evidence_source,
        "account_id": str(scope.account_id),
        "venue": scope.venue,
        "payout_sub_account": scope.payout_sub_account,
        "payout_master_account": scope.payout_master_account,
        "observer_id": str(scope.observer_id),
        "key_id": identity.key_id,
        "reserve_read_key_fp": scope.reserve_read_key_fp,
        "master_read_key_fp": scope.master_read_key_fp,
        "emitted_at": render_timestamp(emitted_at),
        "source_seq_start": source_seq_start,
        "source_seq_end": source_seq_start + len(sequenced) - 1,
        "payload_digest": payload_digest(sequenced),
    }
    batch = {**header, "facts": sequenced, "signature": identity.sign_header(header)}
    validate_payout_account_fact_batch(batch)
    return batch


# ---- signing preimage and verification --------------------------------------


def signing_header(batch: Mapping[str, Any]) -> dict[str, Any]:
    """The closed signing header: every header field, nothing else."""

    keys = frozenset(batch)
    header_keys = frozenset(SIGNING_HEADER_FIELDS)
    if keys not in {header_keys, header_keys | frozenset(SIGNING_EXCLUDED_FIELDS)}:
        raise PayoutAccountFactContractError(
            "schema_violation", "batch fields differ from the v1 signing header"
        )
    return {field: batch[field] for field in SIGNING_HEADER_FIELDS}


def signing_preimage(batch: Mapping[str, Any]) -> bytes:
    return SIGNING_DOMAIN + canonical_json_bytes(signing_header(batch))


def verify_payout_account_fact_signature(batch: Mapping[str, Any], public_key: bytes) -> None:
    """Check the signature as a strict verifier does; raise signature_invalid."""

    signature_text = batch.get("signature")
    try:
        if not isinstance(signature_text, str) or len(signature_text) != 86:
            raise ValueError("signature must be 86 base64url characters")
        signature = base64.urlsafe_b64decode(signature_text + "==")
        if base64.urlsafe_b64encode(signature).rstrip(b"=").decode("ascii") != signature_text:
            raise ValueError("signature is not canonical base64url")
        if int.from_bytes(signature[32:], "little") >= _ED25519_ORDER:
            raise ValueError("signature scalar is not reduced")
        Ed25519PublicKey.from_public_bytes(public_key).verify(signature, signing_preimage(batch))
    except (ValueError, InvalidSignature) as exc:
        raise PayoutAccountFactContractError(
            "signature_invalid", f"signature does not verify: {exc}", stage="verify"
        ) from exc


# ---- decode checks ----------------------------------------------------------


_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def _refuse_lone_surrogates(value: Any) -> None:
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if _LONE_SURROGATE.search(item):
                raise PayoutAccountFactContractError(
                    "schema_violation", "a string holds a lone surrogate"
                )
        elif isinstance(item, dict):
            stack.extend(item)
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)


def _read_strict_json(raw: str | bytes, what: str) -> Any:
    """Parse contract bytes, refusing binary floats, repeated members and bad text.

    Bytes must be strict UTF-8 without a byte order mark; ``json.loads`` alone
    would also take UTF-16, UTF-32 and a UTF-8 BOM. A lone surrogate, raw or
    written as an escape, is refused: it has no UTF-8 encoding, so the value
    could not be canonicalized.
    """

    if isinstance(raw, (bytes, bytearray)):
        try:
            text = bytes(raw).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PayoutAccountFactContractError(
                "schema_violation", f"{what} bytes are not UTF-8: {exc.reason}"
            ) from exc
    elif isinstance(raw, str):
        text = raw
    else:
        raise PayoutAccountFactContractError("schema_violation", f"a {what} is text or bytes")
    if text.startswith("\ufeff"):
        raise PayoutAccountFactContractError("schema_violation", f"{what} starts with a BOM")
    if _LONE_SURROGATE.search(text):
        raise PayoutAccountFactContractError("schema_violation", f"{what} holds a lone surrogate")

    def refuse_float(text: str) -> Any:
        raise PayoutAccountFactContractError("binary_float", f"binary float {text} in {what}")

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise PayoutAccountFactContractError("schema_violation", f"repeated member {key}")
            result[key] = value
        return result

    def refuse_constant(text: str) -> Any:
        raise PayoutAccountFactContractError("binary_float", f"non-finite number {text}")

    try:
        value = json.loads(
            text,
            parse_float=refuse_float,
            parse_constant=refuse_constant,
            object_pairs_hook=unique,
        )
    except ValueError as exc:
        if isinstance(exc, PayoutAccountFactContractError):
            raise
        raise PayoutAccountFactContractError("schema_violation", f"not JSON: {exc}") from exc
    _refuse_lone_surrogates(value)
    return value


def decode_payout_account_fact_batch(raw: str | bytes) -> dict[str, Any]:
    """Parse batch bytes strictly (see ``_read_strict_json``), then validate."""

    value = _read_strict_json(raw, "batch")
    validate_payout_account_fact_batch(value)
    return value


# JSON Schema patterns use ECMA-262 semantics, where "$" without the multiline
# flag matches only at the end of the input. Python's "$" also matches before
# one trailing newline, which would let "id\n" through; "\Z" is the ECMA "$".
_UNESCAPED_DOLLAR = re.compile(r"(?<!\\)((?:\\\\)*)\$")


@cache
def _ecma_pattern(pattern: str) -> re.Pattern[str]:
    return re.compile(_UNESCAPED_DOLLAR.sub(r"\1\\Z", pattern))


def _ecma_pattern_keyword(validator: Any, pattern: str, instance: Any, schema: Any) -> Any:
    if validator.is_type(instance, "string") and not _ecma_pattern(pattern).search(instance):
        yield ValidationError(f"{instance!r} does not match {pattern!r}")


_EcmaPatternValidator = validators.extend(Draft202012Validator, {"pattern": _ecma_pattern_keyword})


@lru_cache(maxsize=1)
def schema_validator() -> Any:
    """The published schema checked with ECMA-262 pattern semantics, as a consumer must."""

    return _EcmaPatternValidator(payout_account_fact_batch_schema())


def _decimal_fields(batch: Mapping[str, Any]) -> Iterable[tuple[str, object, bool]]:
    facts = batch.get("facts")
    if not isinstance(facts, list):
        return
    for index, fact in enumerate(facts):
        if not isinstance(fact, dict):
            continue
        path = f"$.facts[{index}]"
        flows = fact.get("flows")
        for row_index, row in enumerate(flows if isinstance(flows, list) else []):
            if isinstance(row, dict):
                if "amount" in row:
                    yield f"{path}.flows[{row_index}].amount", row["amount"], True
                if "fee" in row:
                    yield f"{path}.flows[{row_index}].fee", row["fee"], False
        reserve = fact.get("reserve")
        if isinstance(reserve, dict):
            for name in ("opening_balances", "closing_balances"):
                items = reserve.get(name)
                for item_index, item in enumerate(items if isinstance(items, list) else []):
                    if isinstance(item, dict) and "amount" in item:
                        yield f"{path}.reserve.{name}[{item_index}].amount", item["amount"], False
        master = fact.get("master")
        if isinstance(master, dict) and isinstance(master.get("balance_check"), dict):
            cap = master["balance_check"].get("idle_cap")
            if cap is not None:
                yield f"{path}.master.balance_check.idle_cap", cap, False


def validate_payout_account_fact_batch(batch: Any) -> None:
    """Every decode check: decimals, schema, digests, then the cross-field rules.

    Signature and registration checks need a key and a registration; see
    ``verify_payout_account_fact_signature`` and ``check_registration``.
    """

    if not isinstance(batch, dict):
        raise PayoutAccountFactContractError("schema_violation", "a batch is a JSON object")
    _check_decimals_then_schema(batch, _decimal_fields(batch), schema_validator())
    if batch["payload_digest"] != payload_digest(batch["facts"]):
        raise PayoutAccountFactContractError(
            "digest_mismatch", "payload_digest differs from the facts"
        )
    for index, fact in enumerate(batch["facts"]):
        for side in SIDES:
            if fact[side]["content_digest"] != side_content_digest(fact["flows"], side):
                raise PayoutAccountFactContractError(
                    "digest_mismatch", f"$.facts[{index}].{side}.content_digest differs"
                )
    _check_batch_rules(batch)


def _invariant(condition: bool, message: str) -> None:
    if not condition:
        raise PayoutAccountFactContractError("invariant_violation", message)


def _check_batch_rules(batch: Mapping[str, Any]) -> None:
    facts = batch["facts"]
    _invariant(
        batch["source_seq_end"] == batch["source_seq_start"] + len(facts) - 1,
        "source_seq_end must be source_seq_start + len(facts) - 1",
    )
    for index, fact in enumerate(facts):
        _invariant(
            fact["seq"] == batch["source_seq_start"] + index,
            f"facts[{index}].seq must be source_seq_start + {index}",
        )
    _invariant(
        batch["batch_kind"] == "regular" or len(facts) == 1,
        "a reattest or rebaseline batch carries exactly one window",
    )
    _invariant(
        batch["reserve_read_key_fp"] != batch["master_read_key_fp"],
        "the reserve and master read-only keys must be different keys",
    )
    fact_ids = [fact["fact_id"] for fact in facts]
    _invariant(len(set(fact_ids)) == len(fact_ids), "each window of a batch has its own fact_id")
    emitted_at = parse_timestamp(batch["emitted_at"], "$.emitted_at")
    previous_through: datetime | None = None
    for index, fact in enumerate(facts):
        coverage_from = parse_timestamp(fact["coverage_from"], f"facts[{index}].coverage_from")
        through = parse_timestamp(fact["observed_through"], f"facts[{index}].observed_through")
        if previous_through is not None:
            _invariant(
                coverage_from == previous_through,
                f"facts[{index}].coverage_from must equal the previous observed_through",
            )
        previous_through = through
        if batch["batch_kind"] == "rebaseline":
            _invariant(coverage_from <= through, "coverage_from must not follow observed_through")
        else:
            _invariant(coverage_from < through, "coverage_from must precede observed_through")
        _invariant(emitted_at >= through, "a window is emitted only after its observed_through")
        _check_window(batch, fact, index, coverage_from, through)


def _check_window(
    batch: Mapping[str, Any],
    fact: Mapping[str, Any],
    index: int,
    coverage_from: datetime,
    through: datetime,
) -> None:
    path = f"facts[{index}]"
    flows = fact["flows"]
    _invariant(len(flows) <= MAX_FLOWS_PER_WINDOW, f"{path} has too many flows")
    seen: set[tuple[str, str]] = set()
    order: list[tuple[int, datetime, str]] = []
    by_id: dict[tuple[str, str], Mapping[str, Any]] = {}
    for row_index, row in enumerate(flows):
        row_path = f"{path}.flows[{row_index}]"
        identity = (row["side"], row["cash_flow_id"])
        _invariant(identity not in seen, f"{row_path} repeats a cash_flow_id on its side")
        seen.add(identity)
        by_id[identity] = row
        effective = parse_timestamp(row["balance_effective_at"], row_path)
        order.append((SIDES.index(row["side"]), effective, row["cash_flow_id"]))
        _invariant(effective <= through, f"{row_path} takes effect after observed_through")
        _invariant(
            row["late"] == (effective < coverage_from),
            f"{row_path}.late must say whether balance_effective_at precedes coverage_from",
        )
        if row["kind"] == "other_in" or row["kind"] == "other_out":
            venue_type = row["cash_flow_id"].split(":")[1]
            _invariant(
                row["venue_type"] == venue_type and venue_type not in RESERVED_VENUE_TYPES,
                f"{row_path}.venue_type must name the cash_flow_id's record type",
            )
    _invariant(order == sorted(order), f"{path}.flows must be ordered by side, time and id")
    for row_index, row in enumerate(flows):
        row_path = f"{path}.flows[{row_index}]"
        if row["kind"] == "withdrawal_refund":
            original = by_id.get((row["side"], row["cash_flow_id"].removesuffix(":refund")))
            if original is not None:
                _invariant(
                    original["venue_status"] in UNPAID_TERMINAL_STATUSES
                    and original["currency"] == row["currency"],
                    f"{row_path} refunds a withdrawal that did not fail in its currency",
                )
        if row["kind"] == "reversal_refund_in" and row["cash_flow_id"].startswith(
            "binance:deposit:"
        ):
            _invariant(
                row["refund_source"] == "unknown",
                f"{row_path}: a deposit names no payer, so its refund_source is unknown",
            )
        if row["kind"] == "payout_uid_transfer":
            payout_at = parse_timestamp(row["balance_effective_at"], row_path)
            for side, funding_kind in (("master", "funding_in"), ("reserve", "funding_out")):
                funding = by_id.get((side, row["funding_cash_flow_id"]))
                if funding is None:
                    continue
                _invariant(
                    funding["kind"] == funding_kind
                    and funding["currency"] == row["currency"]
                    and parse_timestamp(funding["balance_effective_at"], row_path) <= payout_at,
                    f"{row_path} follows a funding transfer of another kind, currency or later "
                    "instant",
                )
        if row.get("evidence_side") == "reserve":
            counterpart = {"funding_in": "funding_out", "return_out": "return_in"}[row["kind"]]
            source = by_id.get(("reserve", row["cash_flow_id"]))
            _invariant(
                source is not None
                and source["kind"] == counterpart
                and all(
                    source[name] == row[name]
                    for name in (
                        "amount",
                        "currency",
                        "fee",
                        "fee_currency",
                        "balance_effective_at",
                        "venue_status",
                    )
                ),
                f"{row_path} is substituted from a reserve row the window does not carry",
            )
    reserve, master = fact["reserve"], fact["master"]
    for side, manifest in (("reserve", reserve), ("master", master)):
        side_path = f"{path}.{side}"
        _invariant(
            manifest["flows_count"] == sum(1 for row in flows if row["side"] == side),
            f"{side_path}.flows_count differs from its rows",
        )
        reasons = manifest["incomplete_reasons"]
        _invariant(reasons == sorted(set(reasons)), f"{side_path}.incomplete_reasons unsorted")
        _invariant(
            manifest["cash_flows_complete"] == (not reasons),
            f"{side_path}.cash_flows_complete must hold exactly when no reason is given",
        )
        if manifest["cash_flows_complete"]:
            _invariant(manifest["watermark"] is not None, f"{side_path} complete needs watermark")
        if manifest["watermark"] is not None:
            # A watermark must be a real instant on either side; only a
            # complete side must reach observed_through.
            watermark = parse_timestamp(manifest["watermark"], f"{side_path}.watermark")
            if manifest["cash_flows_complete"]:
                _invariant(watermark >= through, f"{side_path}.watermark precedes observed_through")
    for name in ("opening_balances", "closing_balances"):
        balances = reserve[name]
        if balances is not None:
            currencies = [item["currency"] for item in balances]
            _invariant(
                currencies == sorted(set(currencies)),
                f"{path}.reserve.{name} must be ordered by currency without repeats",
            )
    if reserve["cash_flows_complete"]:
        _invariant(
            reserve["opening_balances"] is not None
            and reserve["closing_balances"] is not None
            and reserve["other_wallets_zero"] is not None,
            f"{path}.reserve complete needs both balances and the other-wallet sentinel",
        )
    checks = fact["key_checks"]
    expected_fps = (batch["reserve_read_key_fp"], batch["master_read_key_fp"])
    for check, role, fingerprint, manifest in zip(
        checks, KEY_ROLES, expected_fps, (reserve, master), strict=True
    ):
        check_path = f"{path}.key_checks[{KEY_ROLES.index(role)}]"
        _invariant(check["role"] == role, f"{check_path}.role must be {role}")
        _invariant(check["key_fp"] == fingerprint, f"{check_path}.key_fp differs from header")
        checked_at = parse_timestamp(check["checked_at"], f"{check_path}.checked_at")
        _invariant(
            coverage_from <= checked_at <= through,
            f"{check_path}.checked_at must fall within the window",
        )
        restrictions = check["restrictions"]
        if check["outcome"] == "unavailable":
            _invariant(restrictions is None, f"{check_path} unavailable carries no answer")
        else:
            _invariant(restrictions is not None, f"{check_path} needs the venue answer")
            _invariant(
                (check["outcome"] == "conforming") == key_restrictions_conform(restrictions),
                f"{check_path}.outcome disagrees with the restrictions it reports",
            )
        reason = {"nonconforming": "key_nonconforming", "unavailable": "key_check_unavailable"}
        for outcome, reason_name in reason.items():
            _invariant(
                (check["outcome"] == outcome) == (reason_name in manifest["incomplete_reasons"]),
                f"{check_path}.outcome and the side's {reason_name} reason must agree",
            )
    if batch["batch_kind"] == "rebaseline":
        _invariant(
            reserve["flows_count"] == 0
            and reserve["cash_flows_complete"]
            and reserve["opening_balances"] == reserve["closing_balances"],
            f"{path}: a rebaseline window reads the reserve once and carries no reserve flow",
        )
    check = master["balance_check"]
    check_path = f"{path}.master.balance_check"
    if check["status"] == "evaluated":
        _invariant(
            master["cash_flows_complete"],
            f"{check_path} is evaluated only on a complete master side",
        )
        _invariant(
            check["pass_through_cutoff"] is not None
            and check["balance_not_below_pass_through"] is not None,
            f"{check_path} evaluated needs its cutoff and the lower-bound result",
        )
        _invariant(
            check["balance_within_idle_cap"] is not None and check["idle_cap"] is not None,
            f"{check_path} evaluated needs the upper-bound result and its cap",
        )
        cutoff = parse_timestamp(check["pass_through_cutoff"], f"{check_path}.cutoff")
        _invariant(cutoff <= through, f"{check_path}.pass_through_cutoff follows the window")
    else:
        _invariant(
            all(
                check[name] is None
                for name in (
                    "pass_through_cutoff",
                    "balance_not_below_pass_through",
                    "balance_within_idle_cap",
                    "idle_cap",
                )
            ),
            f"{check_path} reports no result unless evaluated",
        )


def check_registration(batch: Mapping[str, Any], registration: Mapping[str, Any]) -> None:
    """Admission: the header names exactly the registered account, master and keys."""

    for field in (
        "tenant_id",
        "trading_mode",
        "account_id",
        "venue",
        "payout_sub_account",
        "payout_master_account",
        "key_id",
        "reserve_read_key_fp",
        "master_read_key_fp",
    ):
        if batch[field] != registration[field]:
            raise PayoutAccountFactContractError(
                "registration_mismatch",
                f"{field} differs from the active registration",
                stage="admission",
            )


# ---- schema -----------------------------------------------------------------

_DECIMAL_SCALE_AND_DIGITS = r"(?![^.]*\.[0-9]{29})(?=(?:0\.0*)?(?:[0-9]\.?){1,29}$)"


def _pending(*waits_on: str) -> str:
    tests = [item for item in waits_on if item.startswith("T")]
    parts = [f"venue verification {', '.join(tests)}"] if tests else []
    if "alignment" in waits_on:
        parts.append("alignment with the payout service")
    return " Revisable: waits on " + " and ".join(parts) + "."


def payout_account_fact_batch_schema() -> dict[str, Any]:
    """The published JSON Schema (draft 2020-12) of a batch."""

    uuid = {"$ref": "#/$defs/uuid"}
    timestamp = {"$ref": "#/$defs/timestamp"}
    nullable_timestamp = {"oneOf": [timestamp, {"type": "null"}]}
    digest = {"$ref": "#/$defs/digest"}
    currency = {"$ref": "#/$defs/currency"}
    account = {
        "type": "string",
        "minLength": 1,
        "maxLength": 128,
        "pattern": r"^[^\s\x00-\x1f\x7f](?:[^\x00-\x1f\x7f]{0,126}[^\s\x00-\x1f\x7f])?$",
    }
    extra_field_schemas: dict[str, dict[str, Any]] = {
        "external_reference": {
            "description": "The chain transaction hash, null until known and for an "
            "internal transfer.",
            "oneOf": [
                {"type": "string", "minLength": 1, "maxLength": 128, "pattern": r"^[\x21-\x7e]+$"},
                {"type": "null"},
            ],
        },
        "network": {
            "description": "The venue's network code, null until known." + _pending("alignment"),
            "oneOf": [
                {"type": "string", "pattern": r"^[A-Z0-9_]{1,32}$"},
                {"type": "null"},
            ],
        },
        "memo_present": {
            "description": "Whether the transfer carried a memo or tag; never the memo itself.",
            "type": "boolean",
        },
        "payout_tag": {
            "description": "The payout tag exactly as the venue records it on the withdrawal "
            "(withdrawOrderId)." + _pending("T3"),
            "type": "string",
            "pattern": r"^[A-Za-z0-9_-]{1,64}$",
        },
        "funding_cash_flow_id": {
            "description": "The funding transfer this untagged payout follows; the collection "
            "list named that transfer with the intent payout amount the row's amount equals."
            + _pending("T5"),
            "type": "string",
            "pattern": ID_SOURCE_PATTERNS["sub_transfer"],
        },
        "reversed_cash_flow_id": {
            "description": "The payout this listed refund reverses, as the collection list "
            "names it.",
            "type": "string",
            "pattern": rf"^binance:(?:withdraw|pay):{_VENUE_ID}$",
        },
        "refund_source": {
            "description": "The observer's in-process judgement of whether the refund came "
            "from the payout's receiver; the counterparty itself is never reported."
            + _pending("T5", "T6"),
            "enum": list(REFUND_SOURCES),
        },
        "venue_type": {
            "description": "The venue record type of an other balance change; it is also "
            "the middle part of the cash_flow_id.",
            "type": "string",
            "pattern": r"^[a-z][a-z0-9_]{0,31}$",
        },
        "evidence_side": {
            "description": "master when the master's own transfer history lists the row; "
            "reserve when the row is substituted from the reserve row of the same id because "
            "the master history does not list it." + _pending("T2"),
            "enum": list(SIDES),
        },
    }
    id_descriptions = {
        "sub_transfer": "binance:sub_transfer:{tranId}; one transfer carries the same id on "
        "both sides." + _pending("T2"),
        "withdraw": "binance:withdraw:{id}." + _pending("T3"),
        "withdraw_refund": "the refunded withdrawal's id with the suffix :refund.",
        "pay": "binance:pay:{transactionId}." + _pending("T5"),
        "deposit": "binance:deposit:{id}." + _pending("T6"),
        "other": "binance:{venue_type}:{id}, a record type other than sub_transfer, withdraw, "
        "pay and deposit.",
    }
    row_defs: dict[str, Any] = {}
    row_refs: dict[str, list[dict[str, str]]] = {side: [] for side in SIDES}
    for rule in FLOW_KIND_RULES:
        for source in rule.id_sources:
            extras = _row_extra_fields(rule, source)
            name = f"flow_{rule.side}_{rule.kind}"
            if len(rule.id_sources) > 1:
                name += f"_{source}"
            properties: dict[str, Any] = {
                "side": {"const": rule.side},
                "kind": {"const": rule.kind},
                "cash_flow_id": {
                    "description": id_descriptions[source],
                    "type": "string",
                    "pattern": ID_SOURCE_PATTERNS[source],
                },
                "amount": {"$ref": "#/$defs/positive_decimal"},
                "currency": currency,
                "fee": {"$ref": "#/$defs/unsigned_decimal"},
                "fee_currency": currency,
                "balance_effective_at": {
                    "description": "The venue instant the flow changes the balance, by type: a "
                    "transfer's time, a deposit's credit time, a withdrawal's apply or "
                    "completion time, a refund's terminal time (the first observation of the "
                    "terminal state when the venue has no field)." + _pending("T2", "T3", "T4"),
                    **timestamp,
                },
                "venue_status": {
                    "description": "Withdrawals 0, 2, 4 and 7 are pending, 6 succeeded, 1 "
                    "canceled, 3 rejected; transfers PROCESS, SUCCESS and FAILURE are pending, "
                    "succeeded and failed."
                    + (_pending("T5") if source == "pay" else "")
                    + (_pending("T4") if source == "withdraw" else "")
                    + (
                        " Revisable: the deposit status mapping is not fixed yet."
                        if source == "deposit"
                        else ""
                    ),
                    "enum": list(ID_SOURCE_STATUSES[source]),
                },
                "late": {
                    "description": "balance_effective_at precedes this window's coverage_from.",
                    "type": "boolean",
                },
            }
            for extra in extras:
                properties[extra] = extra_field_schemas[extra]
            if rule.kind == "reversal_refund_in" and source == "deposit":
                properties["refund_source"] = {
                    "description": "A deposit record names no payer, so revision 1 reports "
                    "unknown for a refund by deposit." + _pending("T6"),
                    "enum": ["unknown"],
                }
            if rule.kind == "withdrawal_refund":
                properties["amount"] = {
                    "description": "Whether the refund includes the fee is pending."
                    + _pending("T4"),
                    "$ref": "#/$defs/positive_decimal",
                }
            row_defs[name] = {
                "description": rule.description + ".",
                "type": "object",
                "additionalProperties": False,
                "required": list(properties),
                "properties": properties,
            }
            row_refs[rule.side].append({"$ref": f"#/$defs/{name}"})
    restriction_properties = {flag: {"type": "boolean"} for flag in REQUIRED_RESTRICTION_FLAGS}
    side_common = {
        "cash_flows_complete": {
            "description": "The observer's claim that every flow of this side in the window "
            "was read; the consumer's own reconciliation decides.",
            "type": "boolean",
        },
        "incomplete_reasons": {
            "type": "array",
            "uniqueItems": True,
            "items": {"enum": list(INCOMPLETE_REASONS)},
        },
        "flows_count": {"type": "integer", "minimum": 0, "maximum": MAX_FLOWS_PER_WINDOW},
        "watermark": {
            "description": "The instant through which every history read for this side "
            "returned complete; null when none did.",
            **nullable_timestamp,
        },
        "content_digest": {
            "description": "sha256(canonical_json(rows of this side, in fact order)).",
            **digest,
        },
    }
    balances = {
        "oneOf": [
            {
                "type": "array",
                "maxItems": 64,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["currency", "amount"],
                    "properties": {
                        "currency": currency,
                        "amount": {"$ref": "#/$defs/unsigned_decimal"},
                    },
                },
            },
            {"type": "null"},
        ]
    }
    window = {
        "type": "object",
        "additionalProperties": False,
        "required": [
            "kind",
            "seq",
            "fact_id",
            "coverage_from",
            "observed_through",
            "reserve",
            "master",
            "key_checks",
            "flows",
        ],
        "properties": {
            "kind": {"const": WINDOW_FACT_KIND},
            "seq": {"type": "integer", "minimum": 1, "maximum": MAX_SEQ},
            "fact_id": uuid,
            "coverage_from": {
                "description": "Equals the observed_through of the account's previous valid "
                "window; both sides share it.",
                **timestamp,
            },
            "observed_through": {
                "description": "The instant the reserve balances were read.",
                **timestamp,
            },
            "reserve": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    *side_common,
                    "opening_balances",
                    "closing_balances",
                    "other_wallets_zero",
                ],
                "properties": {
                    **side_common,
                    "opening_balances": {
                        "description": "Per currency, the reserve's one balance wallet at "
                        "coverage_from; null when the reserve was not read." + _pending("T2", "T8"),
                        **balances,
                    },
                    "closing_balances": {
                        "description": "Per currency, the reserve's one balance wallet at "
                        "observed_through; null when the reserve was not read."
                        + _pending("T2", "T8"),
                        **balances,
                    },
                    "other_wallets_zero": {
                        "description": "Whether the valuation of every other wallet of the "
                        "reserve was zero; null when not read.",
                        "type": ["boolean", "null"],
                    },
                },
            },
            "master": {
                "type": "object",
                "additionalProperties": False,
                "required": [*side_common, "balance_check"],
                "properties": {
                    **side_common,
                    "balance_check": {
                        "description": "The observer's in-process comparison of the master's "
                        "payout wallet read at observed_through with the pass-through amount "
                        "at the same instant; neither amount is reported.",
                        "type": "object",
                        "additionalProperties": False,
                        "required": [
                            "status",
                            "pass_through_cutoff",
                            "balance_not_below_pass_through",
                            "balance_within_idle_cap",
                            "idle_cap",
                        ],
                        "properties": {
                            "status": {
                                "description": "unknown when the observer lost its reading "
                                "before it could compare, could not compare because the "
                                "master side of the window is incomplete, or the collection "
                                "list carried no pass-through amounts; evaluated only on a "
                                "complete master side.",
                                "enum": list(BALANCE_CHECK_STATUSES),
                            },
                            "pass_through_cutoff": {
                                "description": "The cutoff of the pass-through amount the "
                                "collection list supplied, from which the observer carried it "
                                "forward to observed_through.",
                                **nullable_timestamp,
                            },
                            "balance_not_below_pass_through": {
                                "description": "The master's balance is at least the "
                                "pass-through amount; false is a master shortfall.",
                                "type": ["boolean", "null"],
                            },
                            "balance_within_idle_cap": {
                                "description": "The master's USDT and USDC balances "
                                "summed are at most those two currencies' pass-through "
                                "amounts summed plus idle_cap, one sum for both, not a cap "
                                "per currency; false is an idle-balance excess; present "
                                "whenever the check is evaluated.",
                                "type": ["boolean", "null"],
                            },
                            "idle_cap": {
                                "description": "The cap the upper bound used, as the "
                                "collection list supplied it; present whenever the check is "
                                "evaluated.",
                                "oneOf": [{"$ref": "#/$defs/unsigned_decimal"}, {"type": "null"}],
                            },
                        },
                    },
                },
            },
            "key_checks": {
                "description": "The reserve key's then the master key's restriction check, "
                "made before the balances were read.",
                "type": "array",
                "minItems": 2,
                "maxItems": 2,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["role", "key_fp", "checked_at", "outcome", "restrictions"],
                    "properties": {
                        "role": {"enum": list(KEY_ROLES)},
                        "key_fp": digest,
                        "checked_at": timestamp,
                        "outcome": {"enum": list(KEY_CHECK_OUTCOMES)},
                        "restrictions": {
                            "description": "The venue's key-restriction answer as returned, "
                            "without the key; null when the call failed." + _pending("T8"),
                            "oneOf": [
                                {
                                    "type": "object",
                                    "maxProperties": 64,
                                    "propertyNames": {"pattern": r"^[A-Za-z][A-Za-z0-9]{0,63}$"},
                                    "required": list(REQUIRED_RESTRICTION_FLAGS),
                                    "properties": restriction_properties,
                                    "additionalProperties": {"type": ["boolean", "integer"]},
                                },
                                {"type": "null"},
                            ],
                        },
                    },
                },
            },
            "flows": {
                "type": "array",
                "maxItems": MAX_FLOWS_PER_WINDOW,
                "items": {"oneOf": row_refs["reserve"] + row_refs["master"]},
            },
        },
    }
    header_properties: dict[str, Any] = {
        "schema_version": {"const": SCHEMA_VERSION},
        "batch_id": uuid,
        "batch_kind": {"enum": list(BATCH_KINDS)},
        "tenant_id": {
            "type": "string",
            "minLength": 1,
            "maxLength": 64,
            "pattern": "^[A-Za-z0-9_-]+$",
        },
        "trading_mode": {"enum": list(TRADING_MODES)},
        "test_marker": {"type": "boolean"},
        "evidence_source": {"enum": list(EVIDENCE_SOURCES)},
        "account_id": {"description": "The registered payout account.", **uuid},
        "venue": {"const": VENUE},
        "payout_sub_account": {
            "description": "The reserve sub-account, as registered." + _pending("T6"),
            **account,
        },
        "payout_master_account": {
            "description": "The master account the reserve belongs to, as registered."
            + _pending("T6"),
            **account,
        },
        "observer_id": uuid,
        "key_id": {"type": "string", "pattern": _KEY_ID.pattern},
        "reserve_read_key_fp": digest,
        "master_read_key_fp": digest,
        "emitted_at": timestamp,
        "source_seq_start": {"type": "integer", "minimum": 1, "maximum": MAX_SEQ},
        "source_seq_end": {"type": "integer", "minimum": 1, "maximum": MAX_SEQ},
        "payload_digest": digest,
    }
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "custos://gateway-contract/v1/payout_account_fact_batch_v1.schema.json",
        "x-contract-id": CONTRACT_ID,
        "x-contract-revision": CONTRACT_REVISION,
        "title": "Custos PayoutAccountFactBatchV1",
        "description": "One observer's signed report of a payout reserve sub-account and the "
        "payout flows of its master account, one window fact per observation window. "
        "Revision 1 is revisable: fields marked pending wait on venue verifications, on "
        "alignment with the payout service or on venue documentation; see the asset "
        "index's pending_verification list.",
        "type": "object",
        "additionalProperties": False,
        "required": [*SIGNING_HEADER_FIELDS, "facts", "signature"],
        "properties": {
            **header_properties,
            "facts": {
                "type": "array",
                "minItems": 1,
                "maxItems": MAX_WINDOWS_PER_BATCH,
                "items": {"$ref": "#/$defs/fact_payout_account_ledger_window"},
            },
            "signature": {"type": "string", "pattern": "^[A-Za-z0-9_-]{86}$"},
        },
        "allOf": [
            {
                "if": {"properties": {"trading_mode": {"const": "live"}}},
                "then": {
                    "properties": {
                        "test_marker": {"const": False},
                        "evidence_source": {"const": "venue_api"},
                    }
                },
                "else": {
                    "properties": {
                        "test_marker": {"const": True},
                        "evidence_source": {"const": "recorded"},
                    }
                },
            }
        ],
        "$defs": {
            "uuid": {"type": "string", "pattern": _UUID.pattern},
            "digest": {"type": "string", "pattern": _DIGEST.pattern},
            "timestamp": {
                "description": "UTC, at most microsecond precision, written with the "
                "shortest of no, three or six fractional digits.",
                "type": "string",
                "pattern": _TIMESTAMP.pattern,
            },
            "currency": {"type": "string", "pattern": r"^[A-Z0-9]{2,16}$"},
            "positive_decimal": {
                "type": "string",
                "pattern": "^"
                + _DECIMAL_SCALE_AND_DIGITS
                + r"(?:[1-9][0-9]*(?:\.[0-9]*[1-9])?|0\.[0-9]*[1-9])$",
            },
            "unsigned_decimal": {
                "type": "string",
                "pattern": "^"
                + _DECIMAL_SCALE_AND_DIGITS
                + r"(?:0|[1-9][0-9]*)(?:\.[0-9]*[1-9])?$",
            },
            "fact_payout_account_ledger_window": window,
            **row_defs,
        },
        "x-custos-invariants": {
            "subject": SUBJECT_TEMPLATE,
            "stream_key_fields": list(STREAM_KEY_FIELDS),
            "sequence_rule": "facts[i].seq == source_seq_start + i; source_seq_end == "
            "source_seq_start + len(facts) - 1",
            "signing_domain_base64": base64.b64encode(SIGNING_DOMAIN).decode("ascii"),
            "signing_header_fields": list(SIGNING_HEADER_FIELDS),
            "signing_header_excluded_batch_fields": list(SIGNING_EXCLUDED_FIELDS),
            "payload_digest_formula": "sha256(canonical_json(facts))",
            "signing_preimage_formula": "DOMAIN || canonical_json(header)",
            "signature": SIGNATURE_RULE,
            "canonicalization": CANONICALIZATION,
            "rules": list(BATCH_RULES),
        },
    }


BATCH_RULES: Final[tuple[str, ...]] = (
    "a reattest or rebaseline batch carries exactly one window; a regular batch one to 16",
    "the windows of a batch have distinct fact_ids",
    "within a batch, each window's coverage_from equals the previous window's "
    "observed_through; coverage_from precedes observed_through, or equals it in a rebaseline",
    "emitted_at is not earlier than any window's observed_through",
    "reserve_read_key_fp and master_read_key_fp differ, and key_checks[0] and key_checks[1] "
    "carry them with roles reserve_read and master_read",
    "a key check's checked_at is not earlier than its window's coverage_from nor later than "
    "its observed_through",
    "a key check is conforming exactly when every required restriction member is a boolean, "
    "enableReading and ipRestrict are true and every other boolean member is false; "
    "unavailable carries no answer; a nonconforming or unavailable check puts "
    "key_nonconforming or key_check_unavailable on its side, and only then",
    "a side's cash_flows_complete holds exactly when incomplete_reasons is empty; a complete "
    "side has a watermark not earlier than observed_through; a complete reserve has both "
    "balance lists and other_wallets_zero",
    "flows_count and content_digest of each side match that side's rows",
    "rows are ordered reserve first, then by balance_effective_at, then by cash_flow_id; a "
    "cash_flow_id appears once per side and window",
    "balance_effective_at is not later than observed_through; late holds exactly when it "
    "precedes coverage_from",
    "a withdrawal_refund whose withdrawal is in the same window refunds a failed, canceled or "
    "rejected withdrawal in the same currency",
    "a master funding_in or return_out with evidence_side reserve copies the amount, "
    "currency, fee, time and status of the reserve funding_out or return_in of the same id "
    "in the same window",
    "an other_in or other_out row's venue_type is its cash_flow_id's record type",
    "a reversal_refund_in by deposit has refund_source unknown",
    "a payout_uid_transfer whose funding transfer is in the same window names a master "
    "funding_in or reserve funding_out of the same currency that takes effect no later than "
    "the payout",
    "balance lists are ordered by currency without repeats",
    "a rebaseline window has no reserve rows, a complete reserve side and equal opening and "
    "closing balances",
    "a balance_check reports results only when evaluated; it is evaluated only on a complete "
    "master side; evaluated carries the cutoff, which "
    "is not later than observed_through, the lower-bound result, the upper-bound result and "
    "idle_cap",
)


# ---- the collection list ----------------------------------------------------
#
# Once per observation window the consumer hands the observer a read-only list
# of what to collect on the master side beyond the tagged payouts: the refunds
# of reversed payouts, the payout amount of each funding transfer whose payout
# is an untagged Pay outflow, and the pass-through amounts the master balance
# check starts from. The consumer produces the list and the observer consumes
# it, the other way round from the batch, so the observer refuses a malformed
# list as strictly as the consumer refuses a malformed batch. The list is not
# signed under this contract: the consumer's signed read interface carries it,
# and that interface's signature covers the list's canonical bytes.

COLLECTION_LIST_CONTRACT_ID: Final = "alephain.custos.payout_account_collection_list.v1"
COLLECTION_LIST_CONTRACT_REVISION: Final = 1
COLLECTION_LIST_SCHEMA_VERSION: Final = 1
MAX_LIST_ENTRIES: Final = MAX_FLOWS_PER_WINDOW
MAX_LIST_CURRENCIES: Final = 64
LISTED_REFUND_PATTERN: Final = rf"^binance:(?:deposit|pay):{_VENUE_ID}$"
LISTED_REVERSED_PATTERN: Final = rf"^binance:(?:withdraw|pay):{_VENUE_ID}$"
COLLECTION_LIST_SCOPE_FIELDS: Final = ("tenant_id", "trading_mode", "account_id", "venue")


@dataclass(frozen=True, slots=True)
class ListedReversalRefund:
    """A refund a reversed receipt named that the consumer has not matched yet."""

    refund_cash_flow_id: str
    reversed_cash_flow_id: str
    # The venue instant of the payout it reverses; the observer reads the
    # master's inflows from there, so a refund made before it was listed is found.
    reversed_balance_effective_at: datetime

    def wire(self) -> dict[str, Any]:
        return {
            "refund_cash_flow_id": self.refund_cash_flow_id,
            "reversed_cash_flow_id": self.reversed_cash_flow_id,
            "reversed_balance_effective_at": render_timestamp(self.reversed_balance_effective_at),
        }


@dataclass(frozen=True, slots=True)
class ListedPayoutFunding:
    """A funding transfer whose payout is an untagged Pay outflow of the master."""

    funding_cash_flow_id: str
    # The intent's payout amount: the observer takes the first master Pay
    # outflow after the transfer, in this currency, whose amount equals it.
    payout_amount: Decimal
    currency: str

    def wire(self) -> dict[str, Any]:
        return {
            "funding_cash_flow_id": self.funding_cash_flow_id,
            "payout_amount": render_decimal(self.payout_amount),
            "currency": self.currency,
        }


@dataclass(frozen=True, slots=True)
class ListedPassThrough:
    """The pass-through amounts at the consumer's cutoff, and the idle cap."""

    cutoff: datetime
    amounts: Mapping[str, Decimal]
    idle_cap: Decimal

    def wire(self) -> dict[str, Any]:
        return {
            "cutoff": render_timestamp(self.cutoff),
            "amounts": _balances(self.amounts),
            "idle_cap": render_decimal(self.idle_cap),
        }


@dataclass(frozen=True, slots=True)
class CollectionListScope:
    """The payout account a list is for, as the observer is registered for it."""

    tenant_id: str
    trading_mode: str
    account_id: UUID
    venue: str = VENUE

    @property
    def test_marker(self) -> bool:
        return self.trading_mode != "live"


def payout_account_collection_list(
    *,
    scope: CollectionListScope,
    list_id: UUID,
    as_of: datetime,
    coverage_from: datetime,
    observed_through: datetime,
    reversal_refunds: Iterable[ListedReversalRefund] = (),
    payout_fundings: Iterable[ListedPayoutFunding] = (),
    pass_through: ListedPassThrough | None = None,
) -> dict[str, Any]:
    """Build one list; entries are ordered here, and the result passes every decode check."""

    value = {
        "schema_version": COLLECTION_LIST_SCHEMA_VERSION,
        "list_id": str(list_id),
        "tenant_id": scope.tenant_id,
        "trading_mode": scope.trading_mode,
        "test_marker": scope.test_marker,
        "account_id": str(scope.account_id),
        "venue": scope.venue,
        "as_of": render_timestamp(as_of),
        "window": {
            "coverage_from": render_timestamp(coverage_from),
            "observed_through": render_timestamp(observed_through),
        },
        "reversal_refunds": sorted(
            (entry.wire() for entry in reversal_refunds),
            key=lambda entry: entry["refund_cash_flow_id"],
        ),
        "untagged_payout_fundings": sorted(
            (entry.wire() for entry in payout_fundings),
            key=lambda entry: entry["funding_cash_flow_id"],
        ),
        "pass_through": None if pass_through is None else pass_through.wire(),
    }
    validate_payout_account_collection_list(value)
    return value


def decode_payout_account_collection_list(raw: str | bytes) -> dict[str, Any]:
    """Parse list bytes as strictly as a batch's, then validate."""

    value = _read_strict_json(raw, "list")
    validate_payout_account_collection_list(value)
    return value


@lru_cache(maxsize=1)
def collection_list_schema_validator() -> Any:
    """The published list schema checked with ECMA-262 pattern semantics."""

    return _EcmaPatternValidator(payout_account_collection_list_schema())


def _list_decimal_fields(value: Mapping[str, Any]) -> Iterable[tuple[str, object, bool]]:
    fundings = value.get("untagged_payout_fundings")
    for index, entry in enumerate(fundings if isinstance(fundings, list) else []):
        if isinstance(entry, dict) and "payout_amount" in entry:
            yield f"$.untagged_payout_fundings[{index}].payout_amount", entry["payout_amount"], True
    pass_through = value.get("pass_through")
    if isinstance(pass_through, dict):
        amounts = pass_through.get("amounts")
        for index, item in enumerate(amounts if isinstance(amounts, list) else []):
            if isinstance(item, dict) and "amount" in item:
                yield f"$.pass_through.amounts[{index}].amount", item["amount"], False
        if "idle_cap" in pass_through:
            yield "$.pass_through.idle_cap", pass_through["idle_cap"], False


def _check_decimals_then_schema(
    value: Any, fields: Iterable[tuple[str, object, bool]], validator: Any
) -> None:
    for path, text, positive in fields:
        if isinstance(text, str):
            try:
                Decimal(text)
            except InvalidOperation:
                continue
            try:
                check_decimal(text, path, positive=positive)
            except PayoutAccountFactContractError as exc:
                if exc.error_class != "schema_violation":
                    raise
    error = best_match(validator.iter_errors(value))
    if error is not None:
        location = "$" + "".join(f"[{part!r}]" for part in error.absolute_path)
        raise PayoutAccountFactContractError(
            "schema_violation", f"{location}: {error.message[:300]}"
        )


def validate_payout_account_collection_list(value: Any) -> None:
    """Every decode check of a list: decimals, schema, then the cross-field rules."""

    if not isinstance(value, dict):
        raise PayoutAccountFactContractError("schema_violation", "a list is a JSON object")
    _check_decimals_then_schema(
        value, _list_decimal_fields(value), collection_list_schema_validator()
    )
    as_of = parse_timestamp(value["as_of"], "$.as_of")
    window = value["window"]
    coverage_from = parse_timestamp(window["coverage_from"], "$.window.coverage_from")
    through = parse_timestamp(window["observed_through"], "$.window.observed_through")
    _invariant(coverage_from <= through, "window.coverage_from must not follow observed_through")
    refunds = value["reversal_refunds"]
    refund_ids = [entry["refund_cash_flow_id"] for entry in refunds]
    _invariant(
        refund_ids == sorted(set(refund_ids)),
        "reversal_refunds must be ordered by refund_cash_flow_id without repeats",
    )
    reversed_ids = [entry["reversed_cash_flow_id"] for entry in refunds]
    _invariant(
        len(set(reversed_ids)) == len(reversed_ids),
        "a reversed payout is listed with one refund",
    )
    for index, entry in enumerate(refunds):
        path = f"reversal_refunds[{index}]"
        _invariant(
            entry["refund_cash_flow_id"] != entry["reversed_cash_flow_id"],
            f"{path}: a refund is not the payout it reverses",
        )
        reversed_at = parse_timestamp(entry["reversed_balance_effective_at"], path)
        _invariant(reversed_at <= as_of, f"{path}: the reversed payout follows the list's as_of")
    funding_ids = [entry["funding_cash_flow_id"] for entry in value["untagged_payout_fundings"]]
    _invariant(
        funding_ids == sorted(set(funding_ids)),
        "untagged_payout_fundings must be ordered by funding_cash_flow_id without repeats",
    )
    pass_through = value["pass_through"]
    if pass_through is not None:
        currencies = [item["currency"] for item in pass_through["amounts"]]
        _invariant(
            currencies == sorted(set(currencies)),
            "pass_through.amounts must be ordered by currency without repeats",
        )
        cutoff = parse_timestamp(pass_through["cutoff"], "$.pass_through.cutoff")
        _invariant(cutoff <= through, "pass_through.cutoff follows the window's observed_through")
        _invariant(cutoff <= as_of, "pass_through.cutoff follows the list's as_of")


def check_collection_list_scope(
    value: Mapping[str, Any],
    scope: CollectionListScope,
    *,
    coverage_from: datetime,
    observed_through: datetime,
) -> None:
    """Admission: the list names the observer's own account and the window it asked for."""

    expected = {
        "tenant_id": scope.tenant_id,
        "trading_mode": scope.trading_mode,
        "account_id": str(scope.account_id),
        "venue": scope.venue,
    }
    for field in COLLECTION_LIST_SCOPE_FIELDS:
        if value[field] != expected[field]:
            raise PayoutAccountFactContractError(
                "registration_mismatch",
                f"{field} differs from the observer's registration",
                stage="admission",
            )
    window = value["window"]
    if window != {
        "coverage_from": render_timestamp(coverage_from),
        "observed_through": render_timestamp(observed_through),
    }:
        raise PayoutAccountFactContractError(
            "registration_mismatch",
            "the list is for another window than the one asked for",
            stage="admission",
        )


COLLECTION_LIST_RULES: Final[tuple[str, ...]] = (
    "window.coverage_from is not later than window.observed_through",
    "reversal_refunds are ordered by refund_cash_flow_id without repeats; a reversed payout "
    "is listed once; a refund differs from the payout it reverses; a reversed payout's "
    "reversed_balance_effective_at is not later than as_of",
    "untagged_payout_fundings are ordered by funding_cash_flow_id without repeats",
    "pass_through.amounts are ordered by currency without repeats; pass_through.cutoff is "
    "not later than window.observed_through nor than as_of",
)


def payout_account_collection_list_schema() -> dict[str, Any]:
    """The published JSON Schema (draft 2020-12) of a collection list."""

    uuid = {"$ref": "#/$defs/uuid"}
    timestamp = {"$ref": "#/$defs/timestamp"}
    currency = {"$ref": "#/$defs/currency"}
    batch_defs = payout_account_fact_batch_schema()["$defs"]
    refund = {
        "description": "A refund a reversed receipt named that the consumer has not matched "
        "yet. The observer collects the master inflow of this id, and no other unlisted "
        "inflow.",
        "type": "object",
        "additionalProperties": False,
        "required": [
            "refund_cash_flow_id",
            "reversed_cash_flow_id",
            "reversed_balance_effective_at",
        ],
        "properties": {
            "refund_cash_flow_id": {
                "description": "The refund's own record, a deposit or a Pay inflow of the "
                "master, as the reversed receipt names it." + _pending("T5", "T6"),
                "type": "string",
                "pattern": LISTED_REFUND_PATTERN,
            },
            "reversed_cash_flow_id": {
                "description": "The payout the refund reverses; the observer reports it on "
                "the refund's reversal_refund_in row.",
                "type": "string",
                "pattern": LISTED_REVERSED_PATTERN,
            },
            "reversed_balance_effective_at": {
                "description": "The balance_effective_at of the reversed payout's row. The "
                "observer reads the master's inflows from this instant, not only the current "
                "window, so a refund made before it was listed is found; a refund outside the "
                "venue's history stays unfound.",
                **timestamp,
            },
        },
    }
    funding = {
        "description": "A funding transfer whose payout is an untagged Pay outflow of the "
        "master: the first one after the transfer, in its currency, whose amount equals "
        "payout_amount. The observer reports it as a payout_uid_transfer row naming this "
        "transfer." + _pending("T5"),
        "type": "object",
        "additionalProperties": False,
        "required": ["funding_cash_flow_id", "payout_amount", "currency"],
        "properties": {
            "funding_cash_flow_id": {
                "description": "The funding transfer from the reserve to the master.",
                "type": "string",
                "pattern": ID_SOURCE_PATTERNS["sub_transfer"],
            },
            "payout_amount": {
                "description": "The payout amount of the funding intent, without the fee: "
                "a Pay record carries no fee field, so the transfer amount less a fee cannot "
                "be matched.",
                "$ref": "#/$defs/positive_decimal",
            },
            "currency": currency,
        },
    }
    pass_through = {
        "description": "What the master balance check starts from; null when the consumer "
        "holds no window complete on both sides yet, and the observer then reports the "
        "check as unknown for the window.",
        "oneOf": [
            {
                "type": "object",
                "additionalProperties": False,
                "required": ["cutoff", "amounts", "idle_cap"],
                "properties": {
                    "cutoff": {
                        "description": "The cutoff C: the observed_through of the consumer's "
                        "latest window complete on both sides. The observer carries the "
                        "amounts forward from C to the window's observed_through with the "
                        "flows it collected in between, counting every master transfer to "
                        "the reserve as a return; it reports C as the balance check's "
                        "pass_through_cutoff.",
                        **timestamp,
                    },
                    "amounts": {
                        "description": "Per currency, the pass-through amount at the cutoff, "
                        "with every master transfer to the reserve deducted as a return "
                        "whether or not a return registration claims it; a currency not "
                        "listed is zero.",
                        "type": "array",
                        "maxItems": MAX_LIST_CURRENCIES,
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["currency", "amount"],
                            "properties": {
                                "currency": currency,
                                "amount": {"$ref": "#/$defs/unsigned_decimal"},
                            },
                        },
                    },
                    "idle_cap": {
                        "description": "The cap of the upper bound: the master's USDT and "
                        "USDC balances summed are at most those two currencies' pass-through "
                        "amounts summed plus this, one sum for both. Two people set it in the "
                        "consumer and it is only ever lowered; raising it needs the decision "
                        "maker. The observer uses it as given and reports it as the balance "
                        "check's idle_cap.",
                        "$ref": "#/$defs/unsigned_decimal",
                    },
                },
            },
            {"type": "null"},
        ],
    }
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "custos://gateway-contract/v1/payout_account_collection_list_v1.schema.json",
        "x-contract-id": COLLECTION_LIST_CONTRACT_ID,
        "x-contract-revision": COLLECTION_LIST_CONTRACT_REVISION,
        "title": "Custos PayoutAccountCollectionListV1",
        "description": "The read-only list a consumer of the payout-account fact batch hands "
        "the payout observer once per observation window: the refunds of reversed payouts "
        "to collect, the payout amount of each funding transfer whose payout is an untagged "
        "Pay outflow, and the pass-through amounts the master balance check starts from. "
        "This contract does not sign the list; the consumer's signed read interface carries "
        "it. Revision 1 is revisable with the batch contract "
        f"{CONTRACT_ID}: fields marked pending wait on venue verifications.",
        "type": "object",
        "additionalProperties": False,
        "required": [
            "schema_version",
            "list_id",
            "tenant_id",
            "trading_mode",
            "test_marker",
            "account_id",
            "venue",
            "as_of",
            "window",
            "reversal_refunds",
            "untagged_payout_fundings",
            "pass_through",
        ],
        "properties": {
            "schema_version": {"const": COLLECTION_LIST_SCHEMA_VERSION},
            "list_id": uuid,
            "tenant_id": {
                "type": "string",
                "minLength": 1,
                "maxLength": 64,
                "pattern": "^[A-Za-z0-9_-]+$",
            },
            "trading_mode": {"enum": list(TRADING_MODES)},
            "test_marker": {"type": "boolean"},
            "account_id": {"description": "The registered payout account.", **uuid},
            "venue": {"const": VENUE},
            "as_of": {
                "description": "The instant the consumer read what the list holds.",
                **timestamp,
            },
            "window": {
                "description": "The observation window the list is for, as the observer "
                "asked for it: the window's coverage_from and observed_through.",
                "type": "object",
                "additionalProperties": False,
                "required": ["coverage_from", "observed_through"],
                "properties": {"coverage_from": timestamp, "observed_through": timestamp},
            },
            "reversal_refunds": {
                "type": "array",
                "maxItems": MAX_LIST_ENTRIES,
                "items": refund,
            },
            "untagged_payout_fundings": {
                "type": "array",
                "maxItems": MAX_LIST_ENTRIES,
                "items": funding,
            },
            "pass_through": pass_through,
        },
        "allOf": [
            {
                "if": {"properties": {"trading_mode": {"const": "live"}}},
                "then": {"properties": {"test_marker": {"const": False}}},
                "else": {"properties": {"test_marker": {"const": True}}},
            }
        ],
        "$defs": {
            name: batch_defs[name]
            for name in (
                "uuid",
                "timestamp",
                "currency",
                "positive_decimal",
                "unsigned_decimal",
            )
        },
        "x-custos-invariants": {
            "canonicalization": CANONICALIZATION,
            "signature": "none under this contract; the consumer's signed read interface "
            "signs the list's canonical bytes",
            "companion_contract": CONTRACT_ID,
            "scope_fields": list(COLLECTION_LIST_SCOPE_FIELDS),
            "rules": list(COLLECTION_LIST_RULES),
        },
    }
