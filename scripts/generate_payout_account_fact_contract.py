#!/usr/bin/env python3
"""Generate the PayoutAccountFactBatch V1 contract assets.

A payout observer signs one batch of window facts about one payout account: the
reserve sub-account in full and the master account's payout flows. This script
publishes the schema, a golden batch, the signing-preimage vector, the
conformance vectors and sequences a consumer runs, and the asset index, each with
its ``.sha256`` sidecar. The contract is a first revision and revisable: the
asset index lists the fields that wait on venue verifications, alignment or
venue documentation.

Every input is a fixed literal and the signing seed is test-only; nothing here
describes a real account. The sequences' expectations are computed by the
reference stream fold below, which states what a consumer must conclude from a
stream of batches.

``--check`` regenerates every asset and compares bytes.
"""

from __future__ import annotations

import argparse
import base64
import copy
import hashlib
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any
from uuid import UUID

from custos.core.payout_account_fact import (
    BATCH_RULES,
    CANONICALIZATION,
    CONTRACT_ID,
    CONTRACT_REVISION,
    FLOW_KINDS,
    MAX_SEQ,
    PENDING_VERIFICATION,
    SIGNATURE_RULE,
    SIGNING_DOMAIN,
    SIGNING_EXCLUDED_FIELDS,
    SIGNING_HEADER_FIELDS,
    STREAM_KEY_FIELDS,
    SUBJECT_TEMPLATE,
    KeyCheck,
    MasterBalanceCheck,
    PayoutAccountBatchScope,
    PayoutAccountFactContractError,
    PayoutAccountFlow,
    PayoutObserverIdentity,
    canonical_json_bytes,
    check_registration,
    decode_payout_account_fact_batch,
    key_fingerprint,
    key_restrictions_conform,
    ledger_window_fact,
    parse_timestamp,
    payload_digest,
    payout_account_fact_batch_schema,
    payout_account_fact_stream_key,
    payout_account_fact_subject,
    render_decimal,
    side_content_digest,
    signed_payout_account_fact_batch,
    signing_header,
    signing_preimage,
    verify_payout_account_fact_signature,
)

ROOT = Path(__file__).resolve().parents[1]
AUTHORITY_COORDINATE = "custos.payout-account-fact.v1"
SCHEMA_PATH = Path("docs/gateway-contract/v1/payout_account_fact_batch_v1.schema.json")
GOLDEN_PATH = Path("docs/authority/payout-account-fact-golden-v1.json")
SIGNING_PREIMAGE_PATH = Path("docs/authority/payout-account-fact-signing-preimage-golden-v1.json")
VECTORS_PATH = Path("docs/authority/conformance/payout-account-fact-batch-v1.vectors.json")
SEQUENCES_PATH = Path("docs/authority/conformance/payout-account-fact-batch-v1.sequences.json")
INDEX_PATH = Path("docs/authority/payout-account-fact-contract-assets-v1.json")

# A test-only signing seed; it signs nothing outside these assets. It differs from
# the RunnerFact vectors' seed: one public key is never registered for both.
TEST_SIGNING_SEED = bytes(range(33, 65))
OTHER_SIGNING_SEED = bytes(range(65, 97))
SCOPE = PayoutAccountBatchScope(
    tenant_id="acme",
    trading_mode="sandbox",
    account_id=UUID("80000000-0000-4000-8000-000000000001"),
    payout_sub_account="reserve.acme@example.invalid",
    payout_master_account="master.acme@example.invalid",
    observer_id=UUID("80000000-0000-4000-8000-000000000002"),
    reserve_read_key_fp=key_fingerprint("example-reserve-read-key"),
    master_read_key_fp=key_fingerprint("example-master-read-key"),
)
LIVE_SCOPE = replace(SCOPE, trading_mode="live")
T0 = datetime(2026, 12, 22, 0, 0, tzinfo=UTC)
WINDOW = timedelta(minutes=30)
SETTLEMENT_DELAY = timedelta(hours=2)
# The master account's idle-balance cap the upper-bound check uses.
IDLE_CAP = Decimal("100")
USDT = "USDT"
# A read-only key's answer, member for member as the venue returns it.
READ_ONLY_RESTRICTIONS: Mapping[str, bool | int] = MappingProxyType(
    {
        "createTime": 1766361600000,
        "enableFixApiTrade": False,
        "enableFixReadOnly": False,
        "enableFutures": False,
        "enableInternalTransfer": False,
        "enableMargin": False,
        "enablePortfolioMarginTrading": False,
        "enableReading": True,
        "enableSpotAndMarginTrading": False,
        "enableVanillaOptions": False,
        "enableWithdrawals": False,
        "ipRestrict": True,
        "permitsUniversalTransfer": False,
    }
)

ERROR_CLASS_DEFINITIONS = {
    "schema_violation": (
        "a message the published schema refuses: a missing or forbidden member, a wrong "
        "type, a value outside its enum or pattern, a bound; also bytes that are not strict "
        "UTF-8 JSON, such as a byte order mark, another encoding or a lone surrogate"
    ),
    "binary_float": "a JSON number where the contract carries a decimal string",
    "non_canonical_decimal": (
        "a decimal string in any spelling other than its one canonical form: no exponent, "
        "no leading zero before other digits, no trailing fractional zero, no negative zero"
    ),
    "decimal_out_of_range": (
        "a decimal the consumer cannot hold: a scale above 28 or a mantissa above 2**96 - 1"
    ),
    "digest_mismatch": "a payload or side content digest that does not match the bytes it covers",
    "invariant_violation": "a batch the schema admits but a rule across its fields refuses",
    "registration_mismatch": (
        "a header naming an account, master account, venue key or signing key other than "
        "the active registration for its account_id"
    ),
    "signature_invalid": "a signature a strict Ed25519 verifier refuses for the registered key",
    "batch_id_conflict": "a batch_id already accepted with a different payload digest",
    "sequence_gap": "a source_seq_start later than the stream's next number",
    "sequence_conflict": (
        "a valid, admitted batch whose number was already accepted with a different digest: "
        "the signing key is suspected compromised and the stream stops"
    ),
    "coverage_discontinuity": (
        "a regular or rebaseline batch whose first coverage_from is not the observed_through "
        "of the last accepted window, or a reattest window starting after it"
    ),
    "stream_halted": "any batch on a stream stopped for a suspected key compromise",
}
ERROR_CLASSES = tuple(ERROR_CLASS_DEFINITIONS)
STAGES = {
    "decode": "refused from the batch bytes alone, before any state changes",
    "admission": (
        "refused after decode by comparing the header with the registration for its "
        "account_id; no state changes"
    ),
    "verify": "refused by the strict signature check against the registered key",
    "sequence": "refused by the stream's state: its accepted batches, numbers and coverage",
}
SCHEMA_COARSE = {"schema_outcome": "accept"}
SCHEMA_OUTCOME = (
    "present only on a vector refused at decode that the published schema admits: the "
    "schema states no rule across fields and digests, and a pattern cannot compare a "
    "mantissa with 2**96 - 1. Every other vector refused at decode is refused by the schema "
    "too; vectors refused at a later stage, and accepted vectors, pass it"
)


def _canonical(value: object) -> bytes:
    return canonical_json_bytes(value)


def _pretty(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _sidecar(path: Path, value: bytes) -> bytes:
    return f"{_sha256(value)}  {path.name}\n".encode("ascii")


def identity() -> PayoutObserverIdentity:
    return PayoutObserverIdentity.from_private_bytes(TEST_SIGNING_SEED)


def other_identity() -> PayoutObserverIdentity:
    return PayoutObserverIdentity.from_private_bytes(OTHER_SIGNING_SEED)


def registration(scope: PayoutAccountBatchScope = SCOPE) -> dict[str, Any]:
    """The registration a consumer holds for the vectors' account."""

    signer = identity()
    return {
        "tenant_id": scope.tenant_id,
        "trading_mode": scope.trading_mode,
        "account_id": str(scope.account_id),
        "venue": scope.venue,
        "payout_sub_account": scope.payout_sub_account,
        "payout_master_account": scope.payout_master_account,
        "key_id": signer.key_id,
        "public_key_hex": signer.public_key_bytes.hex(),
        "reserve_read_key_fp": scope.reserve_read_key_fp,
        "master_read_key_fp": scope.master_read_key_fp,
    }


def _batch_id(name: str) -> UUID:
    digest = hashlib.sha256(f"custos.payout-account.conformance\0{name}".encode()).digest()
    return UUID(bytes=digest[:16], version=4)


def _fact_id(name: str, index: int) -> UUID:
    digest = hashlib.sha256(f"custos.payout-account.fact\0{name}\0{index}".encode()).digest()
    return UUID(bytes=digest[:16], version=4)


def _at(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


def _sub(number: int) -> str:
    return f"binance:sub_transfer:{900000000 + number}"


def _withdraw(number: int) -> str:
    return f"binance:withdraw:{number:032x}"


def _pay(number: int) -> str:
    return f"binance:pay:M_P_{715051042677882880 + number}"


def _deposit(number: int) -> str:
    return f"binance:deposit:{769800519366885376 + number}"


def flow(side: str, kind: str, cash_flow_id: str, amount: str, minute: float, **extra: Any):
    values: dict[str, Any] = {
        "side": side,
        "kind": kind,
        "cash_flow_id": cash_flow_id,
        "amount": Decimal(amount),
        "currency": extra.pop("currency", USDT),
        "fee": Decimal(extra.pop("fee", "0")),
        "fee_currency": extra.pop("fee_currency", USDT),
        "balance_effective_at": _at(minute),
        "venue_status": extra.pop("venue_status", "succeeded"),
    }
    values.update(extra)
    return PayoutAccountFlow(**values)


def address(**extra: Any) -> dict[str, Any]:
    return {
        "external_reference": extra.pop("external_reference", None),
        "network": extra.pop("network", "TRX"),
        "memo_present": extra.pop("memo_present", False),
        **extra,
    }


def checks(
    at: datetime,
    reserve: Mapping[str, bool | int] | None = READ_ONLY_RESTRICTIONS,
    master: Mapping[str, bool | int] | None = READ_ONLY_RESTRICTIONS,
    scope: PayoutAccountBatchScope = SCOPE,
) -> tuple[KeyCheck, KeyCheck]:
    return (
        KeyCheck("reserve_read", scope.reserve_read_key_fp, at, reserve),
        KeyCheck("master_read", scope.master_read_key_fp, at, master),
    )


@dataclass
class WindowSpec:
    start: float
    end: float
    opening: dict[str, str] | None
    flows: list[PayoutAccountFlow] = field(default_factory=list)
    closing: dict[str, str] | None = None
    reserve_key: Mapping[str, bool | int] | None = READ_ONLY_RESTRICTIONS
    master_key: Mapping[str, bool | int] | None = READ_ONLY_RESTRICTIONS
    reserve_reasons: tuple[str, ...] = ()
    master_reasons: tuple[str, ...] = ()
    balance_check: MasterBalanceCheck | None = None
    other_wallets_zero: bool | None = True


def _closing(opening: Mapping[str, str], flows: Sequence[PayoutAccountFlow]) -> dict[str, str]:
    totals = {currency: Decimal(amount) for currency, amount in opening.items()}
    for item in flows:
        if item.side != "reserve" or (
            item.venue_status == "failed" and item.cash_flow_id.startswith("binance:sub_transfer:")
        ):
            continue
        sign = (
            1
            if item.kind
            in {
                "return_in",
                "sub_account_transfer_in",
                "uid_transfer_in",
                "deposit",
                "withdrawal_refund",
                "other_in",
            }
            else -1
        )
        totals[item.currency] = totals.get(item.currency, Decimal(0)) + sign * item.amount
        if item.fee:
            totals[item.fee_currency] = totals.get(item.fee_currency, Decimal(0)) - item.fee
    return {currency: render_decimal(amount) for currency, amount in totals.items()}


def window(name: str, index: int, spec: WindowSpec, scope=SCOPE) -> dict[str, Any]:
    start, end = _at(spec.start), _at(spec.end)
    read = (
        spec.reserve_key is not None
        and key_restrictions_conform(spec.reserve_key)
        and not spec.reserve_reasons
    )
    master_read = (
        spec.master_key is not None
        and key_restrictions_conform(spec.master_key)
        and not spec.master_reasons
    )
    opening = spec.opening if read else None
    closing = spec.closing
    if closing is None and opening is not None:
        closing = _closing(opening, spec.flows)
    if spec.balance_check is not None:
        balance_check = spec.balance_check
    elif master_read:
        balance_check = MasterBalanceCheck(
            status="evaluated",
            pass_through_cutoff=start - SETTLEMENT_DELAY + WINDOW,
            balance_not_below_pass_through=True,
            balance_within_idle_cap=True,
            idle_cap=IDLE_CAP,
        )
    else:
        # An incomplete master side leaves the pass-through amount unknown.
        balance_check = MasterBalanceCheck(status="unknown")
    return ledger_window_fact(
        fact_id=_fact_id(name, index),
        coverage_from=start,
        observed_through=end,
        flows=spec.flows,
        key_checks=checks(start, spec.reserve_key, spec.master_key, scope),
        reserve_opening_balances=None
        if opening is None
        else {k: Decimal(v) for k, v in opening.items()},
        reserve_closing_balances=None
        if closing is None or opening is None
        else {k: Decimal(v) for k, v in closing.items()},
        reserve_other_wallets_zero=spec.other_wallets_zero if opening is not None else None,
        reserve_watermark=end + SETTLEMENT_DELAY if read else None,
        master_watermark=end + SETTLEMENT_DELAY if master_read else None,
        reserve_incomplete_reasons=spec.reserve_reasons,
        master_incomplete_reasons=spec.master_reasons,
        master_balance_check=balance_check,
    )


def batch(
    name: str,
    specs: Sequence[WindowSpec],
    *,
    seq: int = 1,
    kind: str = "regular",
    scope: PayoutAccountBatchScope = SCOPE,
    signer: PayoutObserverIdentity | None = None,
    evidence_source: str | None = None,
) -> dict[str, Any]:
    facts = [window(name, index, spec, scope) for index, spec in enumerate(specs)]
    last = max(parse_timestamp(fact["observed_through"], "end") for fact in facts)
    return signed_payout_account_fact_batch(
        identity=signer or identity(),
        scope=scope,
        batch_id=_batch_id(name),
        batch_kind=kind,
        evidence_source=evidence_source
        or ("venue_api" if scope.trading_mode == "live" else "recorded"),
        emitted_at=last + SETTLEMENT_DELAY + timedelta(seconds=5),
        source_seq_start=seq,
        facts=facts,
    )


def resign(
    value: dict[str, Any],
    *,
    contents: bool = True,
    payload: bool = True,
    signer: PayoutObserverIdentity | None = None,
) -> dict[str, Any]:
    """Re-derive digests and the signature after a mutation, so only the mutation is wrong."""

    if contents:
        for fact in value["facts"]:
            for side in ("reserve", "master"):
                fact[side]["content_digest"] = side_content_digest(fact["flows"], side)
    if payload:
        value["payload_digest"] = payload_digest(value["facts"])
    header = {name: value[name] for name in SIGNING_HEADER_FIELDS}
    value["signature"] = (signer or identity()).sign_header(header)
    return value


# ---- golden -----------------------------------------------------------------


def golden_batch() -> dict[str, Any]:
    """Two windows: an address payout that settles, a reserve top-up and a UID payout."""

    tag = "pt000000000000000000000000000001"
    payout = _withdraw(1)
    first = WindowSpec(
        start=0,
        end=30,
        opening={USDT: "3100"},
        flows=[
            flow("reserve", "funding_out", _sub(1), "100.8", 5),
            flow("reserve", "sub_account_transfer_in", _sub(2), "50", 10),
            flow("master", "funding_in", _sub(1), "100.8", 5, evidence_side="master"),
            flow(
                "master",
                "payout_withdrawal",
                payout,
                "100",
                6,
                fee="0.8",
                venue_status="pending",
                payout_tag=tag,
                **address(),
            ),
        ],
    )
    second = WindowSpec(
        start=30,
        end=60,
        opening={USDT: "3049.2"},
        flows=[
            flow("reserve", "funding_out", _sub(3), "25", 40),
            flow("master", "funding_in", _sub(3), "25", 40, evidence_side="master"),
            flow(
                "master",
                "payout_uid_transfer",
                _pay(1),
                "25",
                45,
                funding_cash_flow_id=_sub(3),
            ),
            flow(
                "master",
                "payout_withdrawal",
                payout,
                "100",
                6,
                fee="0.8",
                payout_tag=tag,
                **address(external_reference="9" * 64),
            ),
        ],
    )
    return batch("golden", [first, second])


def signing_vector(golden: Mapping[str, Any]) -> dict[str, Any]:
    signer = identity()
    header = signing_header(golden)
    canonical_header = _canonical(header)
    preimage = signing_preimage(golden)
    return {
        "schema_version": 1,
        "contract": "custos.payout_account_fact.batch-signing-preimage.v1",
        "authority_coordinate": AUTHORITY_COORDINATE,
        "signing_domain_base64": base64.b64encode(SIGNING_DOMAIN).decode("ascii"),
        "signing_header_fields": list(SIGNING_HEADER_FIELDS),
        "excluded_batch_fields": list(SIGNING_EXCLUDED_FIELDS),
        "canonicalization": CANONICALIZATION,
        "payload_digest": {
            "algorithm": "sha256",
            "formula": "sha256(canonical_json(facts))",
            "value": golden["payload_digest"],
        },
        "header": header,
        "canonical_header_json_base64": base64.b64encode(canonical_header).decode("ascii"),
        "canonical_header_json_sha256": _sha256(canonical_header),
        "signing_preimage_formula": "DOMAIN || canonical_json(header)",
        "signing_preimage_base64": base64.b64encode(preimage).decode("ascii"),
        "signing_preimage_sha256": _sha256(preimage),
        "synthetic_signature": {
            "algorithm": "ed25519",
            "verification": SIGNATURE_RULE,
            "key_id": signer.key_id,
            "public_key_base64": base64.b64encode(signer.public_key_bytes).decode("ascii"),
            "signature_encoding": "base64url-unpadded",
            "signature_base64url_unpadded": golden["signature"],
        },
        "subject": payout_account_fact_subject(golden["tenant_id"], golden["trading_mode"]),
        "stream_key": payout_account_fact_stream_key(golden),
        "runtime_evidence": False,
    }


# ---- conformance vectors ----------------------------------------------------


def raw(value: Mapping[str, Any]) -> str:
    return _canonical(value).decode("utf-8")


def accept(value: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "outcome": "accept",
        "payload_digest": _sha256(_canonical(value["facts"])),
        "envelope_digest": _sha256(_canonical(value)),
        "signing_preimage_hex": signing_preimage(value).hex(),
    }


def reject(error_class: str, stage: str = "decode", **extra: Any) -> dict[str, Any]:
    if error_class not in ERROR_CLASSES or stage not in STAGES:
        raise ValueError(f"no error class {error_class} at stage {stage}")
    return {"outcome": "reject", "error_class": error_class, "stage": stage, **extra}


def _plain(minutes: float = 0, **overrides: Any) -> WindowSpec:
    values: dict[str, Any] = {"start": minutes, "end": minutes + 30, "opening": {USDT: "3100"}}
    values.update(overrides)
    return WindowSpec(**values)


def _reserve_every_kind() -> WindowSpec:
    return _plain(
        flows=[
            flow("reserve", "funding_out", _sub(11), "10", 1),
            flow("reserve", "return_in", _sub(12), "2", 2),
            flow("reserve", "sub_account_transfer_out", _sub(13), "3", 3),
            flow("reserve", "sub_account_transfer_in", _sub(14), "4", 4),
            flow(
                "reserve", "withdrawal", _withdraw(15), "5", 5, venue_status="canceled", **address()
            ),
            flow("reserve", "withdrawal_refund", _withdraw(15) + ":refund", "5", 6),
            flow("reserve", "uid_transfer_out", _pay(16), "6", 7),
            flow("reserve", "uid_transfer_in", _pay(17), "7", 8),
            flow("reserve", "deposit", _deposit(18), "8", 9, **address(network="BSC")),
            flow("reserve", "other_in", "binance:dribblet:19", "0.5", 10, venue_type="dribblet"),
            flow(
                "reserve",
                "other_out",
                "binance:asset_transfer:20",
                "1",
                11,
                venue_type="asset_transfer",
            ),
        ]
    )


def _master_every_kind() -> WindowSpec:
    tag = "pt000000000000000000000000000021"
    return _plain(
        flows=[
            flow("master", "funding_in", _sub(21), "20.8", 1, evidence_side="master"),
            flow(
                "master",
                "payout_withdrawal",
                _withdraw(21),
                "20",
                2,
                fee="0.8",
                venue_status="canceled",
                payout_tag=tag,
                **address(),
            ),
            flow("master", "withdrawal_refund", _withdraw(21) + ":refund", "20.8", 3),
            flow("master", "return_out", _sub(22), "20.8", 4, evidence_side="master"),
            flow(
                "master",
                "reversal_refund_in",
                _deposit(23),
                "30",
                5,
                reversed_cash_flow_id=_withdraw(9),
                refund_source="unknown",
                **address(external_reference="a" * 64),
            ),
            flow(
                "master",
                "reversal_refund_in",
                _pay(24),
                "12",
                6,
                reversed_cash_flow_id=_pay(8),
                refund_source="matches",
            ),
            flow("master", "funding_in", _sub(25), "15", 7, evidence_side="master"),
            flow("master", "payout_uid_transfer", _pay(25), "15", 8, funding_cash_flow_id=_sub(25)),
        ]
    )


def _base() -> dict[str, Any]:
    return batch(
        "base",
        [
            _plain(
                flows=[
                    flow("reserve", "funding_out", _sub(31), "40.5", 2),
                    flow("master", "funding_in", _sub(31), "40.5", 2, evidence_side="master"),
                    flow(
                        "master",
                        "payout_withdrawal",
                        _withdraw(31),
                        "40",
                        3,
                        fee="0.5",
                        payout_tag="pt000000000000000000000000000031",
                        **address(),
                    ),
                ]
            )
        ],
    )


def _mutated(edit: Callable[[dict[str, Any]], Any], **resign_options: Any) -> dict[str, Any]:
    value = copy.deepcopy(_base())
    edit(value)
    return resign(value, **resign_options)


def _row(value: dict[str, Any], index: int = 2) -> dict[str, Any]:
    return value["facts"][0]["flows"][index]


def _set(path: Sequence[Any], item: Any) -> Callable[[dict[str, Any]], None]:
    def edit(value: dict[str, Any]) -> None:
        target: Any = value
        for part in path[:-1]:
            target = target[part]
        target[path[-1]] = item

    return edit


def _drop(path: Sequence[Any]) -> Callable[[dict[str, Any]], None]:
    def edit(value: dict[str, Any]) -> None:
        target: Any = value
        for part in path[:-1]:
            target = target[part]
        del target[path[-1]]

    return edit


def _edits(*edits: Callable[[dict[str, Any]], None]) -> Callable[[dict[str, Any]], None]:
    def edit(value: dict[str, Any]) -> None:
        for item in edits:
            item(value)

    return edit


ROW = ("facts", 0, "flows")
FACT = ("facts", 0)


def _accepted_vectors() -> list[tuple[str, str, dict[str, Any]]]:
    unknown_check = MasterBalanceCheck(status="unknown")
    over_idle = MasterBalanceCheck(
        status="evaluated",
        pass_through_cutoff=_at(-90),
        balance_not_below_pass_through=True,
        balance_within_idle_cap=False,
        idle_cap=IDLE_CAP,
    )
    overprivileged = {**READ_ONLY_RESTRICTIONS, "enableWithdrawals": True}
    late_payout = flow(
        "master",
        "payout_withdrawal",
        _withdraw(41),
        "10",
        -12,
        fee="1",
        venue_status="rejected",
        payout_tag="pt000000000000000000000000000041",
        **address(),
    )
    return [
        ("accept-golden", "the golden batch", golden_batch()),
        ("accept-base", "the batch every mutation vector starts from", _base()),
        (
            "accept-live-empty-window",
            "a live window read from the venue with no flow on either side",
            batch("live-empty", [_plain()], scope=LIVE_SCOPE),
        ),
        (
            "accept-every-reserve-kind",
            "one row of every reserve kind",
            batch("reserve-kinds", [_reserve_every_kind()]),
        ),
        (
            "accept-every-master-kind",
            "one row of every master kind, both refund sources",
            batch("master-kinds", [_master_every_kind()]),
        ),
        (
            "accept-master-row-substituted-from-reserve",
            "a master funding_in the master history does not list, taken from the reserve row",
            batch(
                "substituted",
                [
                    _plain(
                        flows=[
                            flow("reserve", "funding_out", _sub(51), "9", 3),
                            flow("master", "funding_in", _sub(51), "9", 3, evidence_side="reserve"),
                        ]
                    )
                ],
            ),
        ),
        (
            "accept-master-key-overprivileged",
            "a master read-only key that can withdraw: the master side is incomplete",
            batch("overprivileged", [_plain(master_key=overprivileged)]),
        ),
        (
            "accept-reserve-key-check-unavailable",
            "the reserve key check failed: no reserve balances, the side is incomplete",
            batch("reserve-unavailable", [_plain(reserve_key=None)]),
        ),
        (
            "accept-master-history-out-of-range",
            "a master side that could not read its history back far enough",
            batch("master-range", [_plain(master_reasons=("history_out_of_range",))]),
        ),
        (
            "accept-balance-check-unknown",
            "the observer lost its in-memory master reading before comparing",
            batch("check-unknown", [_plain(balance_check=unknown_check)]),
        ),
        (
            "accept-balance-check-idle-cap-exceeded",
            "the upper-bound check evaluated and failed: an idle-balance excess",
            batch("check-idle", [_plain(balance_check=over_idle)]),
        ),
        (
            "accept-balance-check-not-configured",
            "an observer that runs no master balance check",
            batch("check-off", [_plain(balance_check=MasterBalanceCheck())]),
        ),
        (
            "accept-late-flow",
            "a flow taking effect before the window it is first reported in",
            batch(
                "late",
                [
                    _plain(
                        flows=[
                            late_payout,
                            flow("master", "withdrawal_refund", _withdraw(41) + ":refund", "11", 1),
                        ]
                    )
                ],
            ),
        ),
        (
            "accept-sub-second-instants",
            "instants with millisecond and microsecond fractions",
            batch(
                "fractions",
                [
                    _plain(
                        flows=[
                            flow("reserve", "funding_out", _sub(61), "1", 1.0001),
                            flow(
                                "master",
                                "funding_in",
                                _sub(61),
                                "1",
                                1.0001,
                                evidence_side="master",
                            ),
                            flow("reserve", "return_in", _sub(63), "1", 1.25 + 0.000015 / 60),
                            flow("reserve", "return_in", _sub(62), "1", 2.5),
                        ]
                    )
                ],
            ),
        ),
        (
            "accept-rebaseline",
            "a rebaseline window: one reserve reading, no reserve flow",
            batch("rebaseline", [_plain(closing={USDT: "3100"})], kind="rebaseline"),
        ),
        (
            "accept-reattest",
            "a reattest window across a revoked range with flows from the venue history",
            batch(
                "reattest",
                [
                    _plain(
                        start=0,
                        end=240,
                        flows=[
                            flow("reserve", "funding_out", _sub(71), "5", 30),
                            flow("master", "funding_in", _sub(71), "5", 30, evidence_side="master"),
                        ],
                    )
                ],
                kind="reattest",
            ),
        ),
        (
            "accept-two-windows",
            "two contiguous windows in one batch",
            batch("two-windows", [_plain(0), _plain(30)]),
        ),
        (
            "accept-29-digit-mantissa",
            "an amount whose mantissa has 29 digits, written without rounding",
            batch(
                "mantissa-29",
                [
                    _plain(
                        flows=[
                            flow(
                                "master",
                                "funding_in",
                                _sub(91),
                                "1.0000000000000000000000000001",
                                2,
                                evidence_side="master",
                            )
                        ]
                    )
                ],
            ),
        ),
        (
            "accept-seq-at-signed-64-bit-bound",
            "a window numbered with the largest signed 64-bit integer",
            batch("seq-bound", [_plain()], seq=MAX_SEQ),
        ),
        (
            "accept-zero-length-rebaseline",
            "a rebaseline window whose key checks and reading share one instant",
            batch(
                "rebaseline-instant",
                [_plain(end=0, closing={USDT: "3100"})],
                kind="rebaseline",
            ),
        ),
    ]


def _rejected_vectors() -> list[tuple[str, str, dict[str, Any] | str, dict[str, Any]]]:
    other = other_identity()
    base = _base()
    schema = "schema_violation"
    invariant = "invariant_violation"
    vectors: list[tuple[str, str, dict[str, Any] | str, dict[str, Any]]] = []

    def add(vector_id: str, covers: str, value: dict[str, Any] | str, expected: dict) -> None:
        vectors.append((vector_id, covers, value, expected))

    def mutate(vector_id: str, covers: str, error_class: str, *edits, coarse=False, **options):
        expected = reject(error_class, **(SCHEMA_COARSE if coarse else {}))
        add(vector_id, covers, _mutated(_edits(*edits), **options), expected)

    # Schema.
    mutate(
        "reject-reserve-kind-on-master",
        "a reserve kind on the master side",
        schema,
        _set((*ROW, 1, "kind"), "funding_out"),
    )
    mutate(
        "reject-payout-without-tag",
        "a payout withdrawal without its tag",
        schema,
        _drop((*ROW, 2, "payout_tag")),
    )
    mutate(
        "reject-recipient-reported",
        "a beneficiary identifier on a payout row",
        schema,
        _set((*ROW, 2, "recipient_uid"), "123456789"),
    )
    mutate(
        "reject-tag-on-reserve-transfer",
        "a payout tag on a reserve transfer",
        schema,
        _set((*ROW, 0, "payout_tag"), "pt0"),
    )
    mutate(
        "reject-pay-id-on-withdrawal",
        "a Pay identifier on a payout withdrawal",
        schema,
        _set((*ROW, 2, "cash_flow_id"), _pay(31)),
    )
    mutate(
        "reject-unprefixed-venue-id",
        "a venue identifier without its type prefix",
        schema,
        _set((*ROW, 2, "cash_flow_id"), "BN2986088578"),
    )
    mutate(
        "reject-other-venue", "a venue revision 1 does not name", schema, _set(("venue",), "okx")
    )
    mutate(
        "reject-live-test-marker",
        "a live batch with the test marker",
        schema,
        _set(("trading_mode",), "live"),
    )
    mutate(
        "reject-live-recorded",
        "a live batch from recorded responses",
        schema,
        _set(("trading_mode",), "live"),
        _set(("test_marker",), False),
    )
    mutate(
        "reject-sandbox-without-marker",
        "a non-live batch without the test marker",
        schema,
        _set(("test_marker",), False),
    )
    mutate(
        "reject-offset-timestamp",
        "an instant written with an offset",
        schema,
        _set((*FACT, "observed_through"), "2026-12-22T00:30:00+00:00"),
    )
    mutate(
        "reject-nanosecond-timestamp",
        "an instant with nine fractional digits",
        schema,
        _set((*ROW, 0, "balance_effective_at"), "2026-12-22T00:02:00.000000001Z"),
    )
    mutate(
        "reject-padded-fraction",
        "an instant with a fraction longer than needed",
        schema,
        _set((*ROW, 0, "balance_effective_at"), "2026-12-22T00:02:00.500000Z"),
    )
    mutate("reject-zero-amount", "a flow of zero", schema, _set((*ROW, 0, "amount"), "0"))
    mutate("reject-negative-fee", "a negative fee", schema, _set((*ROW, 2, "fee"), "-0.5"))
    mutate(
        "reject-transfer-status-canceled",
        "a transfer with a withdrawal-only status",
        schema,
        _set((*ROW, 0, "venue_status"), "canceled"),
    )
    mutate(
        "reject-unknown-batch-kind",
        "a batch kind outside the enum",
        schema,
        _set(("batch_kind",), "repair"),
    )
    mutate(
        "reject-restrictions-missing-member",
        "a key answer without enableWithdrawals",
        schema,
        _drop((*FACT, "key_checks", 1, "restrictions", "enableWithdrawals")),
    )
    mutate(
        "reject-no-facts", "a batch without a window", schema, _set(("facts",), []), payload=True
    )
    mutate(
        "reject-flows-not-a-list",
        "a window whose flows member is a number",
        schema,
        _set((*FACT, "flows"), 5),
        contents=False,
    )
    mutate(
        "reject-balances-not-a-list",
        "reserve balances that are a boolean",
        schema,
        _set((*FACT, "reserve", "opening_balances"), True),
        payload=True,
    )
    mutate(
        "reject-id-trailing-newline",
        "a batch id followed by a newline",
        schema,
        _set(("batch_id",), "80b7b26f-974d-43de-afac-b2944479a402\n"),
    )
    mutate(
        "reject-cash-flow-id-trailing-newline",
        "a venue identifier followed by a newline",
        schema,
        _set((*ROW, 2, "cash_flow_id"), "binance:withdraw:00000000000000000000000000000001\n"),
    )
    mutate(
        "reject-impossible-watermark-incomplete-side",
        "a watermark that is no real instant on an incomplete side",
        schema,
        _set((*FACT, "master", "cash_flows_complete"), False),
        _set((*FACT, "master", "incomplete_reasons"), ["venue_read_failed"]),
        _set((*FACT, "master", "watermark"), "2026-02-30T00:00:00Z"),
        _set(
            (*FACT, "master", "balance_check"),
            {
                "status": "unknown",
                "pass_through_cutoff": None,
                "balance_not_below_pass_through": None,
                "balance_within_idle_cap": None,
                "idle_cap": None,
            },
        ),
        coarse=True,
    )
    mutate(
        "reject-balance-check-status",
        "a balance check status outside the enum",
        schema,
        _set((*FACT, "master", "balance_check", "status"), "skipped"),
    )
    # Decimals.
    mutate(
        "reject-trailing-zero",
        "a decimal with a trailing fractional zero",
        "non_canonical_decimal",
        _set((*ROW, 0, "amount"), "40.50"),
    )
    mutate(
        "reject-exponent",
        "a decimal in exponent form",
        "non_canonical_decimal",
        _set((*ROW, 2, "amount"), "4E+1"),
    )
    mutate(
        "reject-negative-zero",
        "a negative zero fee",
        "non_canonical_decimal",
        _set((*ROW, 0, "fee"), "-0"),
    )
    mutate(
        "reject-leading-zero",
        "a decimal with a leading zero",
        "non_canonical_decimal",
        _set((*FACT, "reserve", "opening_balances", 0, "amount"), "03100"),
    )
    mutate(
        "reject-scale-29",
        "a decimal with 29 fractional digits",
        "decimal_out_of_range",
        _set((*ROW, 2, "fee"), "0." + "0" * 28 + "1"),
    )
    mutate(
        "reject-mantissa-2-96",
        "a mantissa of 2**96",
        "decimal_out_of_range",
        _set((*FACT, "reserve", "closing_balances", 0, "amount"), "79228162514264337593543950336"),
        coarse=True,
    )
    # A decoder settles these at once: the exponent alone is out of range, and a
    # zero is in range whatever its exponent.
    mutate(
        "reject-huge-exponent-amount",
        "an amount whose exponent alone is out of range",
        "decimal_out_of_range",
        _set((*ROW, 2, "amount"), "1E+999999999999999999"),
    )
    mutate(
        "reject-huge-exponent-zero-fee",
        "a zero fee written with a huge negative exponent",
        "non_canonical_decimal",
        _set((*ROW, 0, "fee"), "0E-999999999999999999"),
    )
    mutate(
        "reject-huge-exponent-zero-balance",
        "a zero balance written with a huge negative exponent",
        "non_canonical_decimal",
        _set((*FACT, "reserve", "closing_balances", 0, "amount"), "0E-999999999999999999"),
    )
    float_batch = raw(base).replace('"amount":"40"', '"amount":40.0', 1)
    add("reject-binary-float", "a binary float amount", float_batch, reject("binary_float"))
    # Digests.
    mutate(
        "reject-payload-digest",
        "a payload digest of other facts",
        "digest_mismatch",
        _set(("payload_digest",), "0" * 64),
        payload=False,
        coarse=True,
    )
    mutate(
        "reject-content-digest",
        "a side content digest of other rows",
        "digest_mismatch",
        _set((*FACT, "master", "content_digest"), "0" * 64),
        contents=False,
        coarse=True,
    )
    # Cross-field rules.
    mutate(
        "reject-seq-not-start",
        "a window numbered off the batch start",
        invariant,
        _set((*FACT, "seq"), 2),
        coarse=True,
    )
    mutate(
        "reject-seq-end",
        "a source_seq_end that does not count the windows",
        invariant,
        _set(("source_seq_end",), 2),
        coarse=True,
    )
    mutate(
        "reject-flows-count",
        "a side count that differs from its rows",
        invariant,
        _set((*FACT, "master", "flows_count"), 3),
        coarse=True,
    )
    mutate(
        "reject-late-wrong",
        "a late flag that contradicts the instant",
        invariant,
        _set((*ROW, 0, "late"), True),
        coarse=True,
    )
    mutate(
        "reject-flow-after-window",
        "a flow taking effect after observed_through",
        invariant,
        _set((*ROW, 2, "balance_effective_at"), "2026-12-22T00:31:00Z"),
        coarse=True,
    )
    mutate(
        "reject-rows-out-of-order",
        "master rows out of time order",
        invariant,
        _set((*ROW, 2, "balance_effective_at"), "2026-12-22T00:01:00Z"),
        coarse=True,
    )
    mutate(
        "reject-repeated-flow",
        "one cash_flow_id twice on a side",
        invariant,
        lambda v: v["facts"][0]["flows"].append(copy.deepcopy(_row(v))),
        _set((*FACT, "master", "flows_count"), 3),
        coarse=True,
    )
    mutate(
        "reject-empty-window",
        "a regular window of no duration",
        invariant,
        _set((*FACT, "observed_through"), "2026-12-22T00:00:00Z"),
        _set((*ROW, 0, "balance_effective_at"), "2026-12-22T00:00:00Z"),
        _set((*ROW, 1, "balance_effective_at"), "2026-12-22T00:00:00Z"),
        _set((*ROW, 2, "balance_effective_at"), "2026-12-22T00:00:00Z"),
        _set((*FACT, "key_checks", 0, "checked_at"), "2026-12-22T00:00:00Z"),
        coarse=True,
    )
    mutate(
        "reject-emitted-early",
        "a batch emitted before its window closed",
        invariant,
        _set(("emitted_at",), "2026-12-22T00:20:00Z"),
        coarse=True,
    )
    mutate(
        "reject-same-read-key",
        "one venue key for both sides",
        invariant,
        _set(("master_read_key_fp",), SCOPE.reserve_read_key_fp),
        _set((*FACT, "key_checks", 1, "key_fp"), SCOPE.reserve_read_key_fp),
        coarse=True,
    )
    mutate(
        "reject-key-fp-differs",
        "a key check of a key the header does not name",
        invariant,
        _set((*FACT, "key_checks", 1, "key_fp"), "1" * 64),
        coarse=True,
    )
    mutate(
        "reject-key-roles-swapped",
        "key checks in the wrong order",
        invariant,
        lambda v: v["facts"][0]["key_checks"].reverse(),
        coarse=True,
    )
    mutate(
        "reject-overprivileged-called-conforming",
        "a key that can withdraw called conforming",
        invariant,
        _set((*FACT, "key_checks", 1, "restrictions", "enableWithdrawals"), True),
        coarse=True,
    )
    mutate(
        "reject-nonconforming-side-complete",
        "a nonconforming key on a complete side",
        invariant,
        _set((*FACT, "key_checks", 1, "restrictions", "enableWithdrawals"), True),
        _set((*FACT, "key_checks", 1, "outcome"), "nonconforming"),
        coarse=True,
    )
    mutate(
        "reject-complete-without-balances",
        "a complete reserve without balances",
        invariant,
        _set((*FACT, "reserve", "closing_balances"), None),
        coarse=True,
    )
    mutate(
        "reject-complete-without-watermark",
        "a complete side without a watermark",
        invariant,
        _set((*FACT, "master", "watermark"), None),
        coarse=True,
    )
    mutate(
        "reject-incomplete-without-reason",
        "an incomplete side with no reason",
        invariant,
        _set((*FACT, "master", "cash_flows_complete"), False),
        coarse=True,
    )
    mutate(
        "reject-refund-of-paid-withdrawal",
        "a refund of a withdrawal that succeeded",
        invariant,
        lambda v: v["facts"][0]["flows"].append(
            {
                **{
                    k: _row(v)[k]
                    for k in (
                        "side",
                        "amount",
                        "currency",
                        "fee",
                        "fee_currency",
                        "venue_status",
                        "late",
                    )
                },
                "kind": "withdrawal_refund",
                "cash_flow_id": _withdraw(31) + ":refund",
                "balance_effective_at": "2026-12-22T00:04:00Z",
            }
        ),
        _set((*FACT, "master", "flows_count"), 3),
        coarse=True,
    )
    mutate(
        "reject-substitute-without-source",
        "a substituted master row with no reserve row",
        invariant,
        _set((*ROW, 1, "evidence_side"), "reserve"),
        _set((*ROW, 0, "cash_flow_id"), _sub(32)),
        coarse=True,
    )
    mutate(
        "reject-balances-unsorted",
        "balances out of currency order",
        invariant,
        _set(
            (*FACT, "reserve", "opening_balances"),
            [{"currency": "USDT", "amount": "3100"}, {"currency": "USDC", "amount": "1"}],
        ),
        coarse=True,
    )
    mutate(
        "reject-check-result-not-evaluated",
        "a lower-bound result without an evaluation",
        invariant,
        _set((*FACT, "master", "balance_check", "status"), "unknown"),
        coarse=True,
    )
    mutate(
        "reject-check-without-upper-bound",
        "an evaluated check without the upper-bound result and its cap",
        invariant,
        _set((*FACT, "master", "balance_check", "balance_within_idle_cap"), None),
        _set((*FACT, "master", "balance_check", "idle_cap"), None),
        coarse=True,
    )
    mutate(
        "reject-check-cap-without-result",
        "an idle cap without the upper-bound result",
        invariant,
        _set((*FACT, "master", "balance_check", "balance_within_idle_cap"), None),
        coarse=True,
    )
    mutate(
        "reject-check-cutoff-later",
        "a pass-through cutoff after the window",
        invariant,
        _set((*FACT, "master", "balance_check", "pass_through_cutoff"), "2026-12-22T01:00:00Z"),
        coarse=True,
    )
    other_kind = batch(
        "other-kind",
        [
            _plain(
                flows=[
                    flow(
                        "reserve",
                        "other_out",
                        "binance:asset_transfer:81",
                        "1",
                        1,
                        venue_type="asset_transfer",
                    )
                ]
            )
        ],
    )
    other_kind["facts"][0]["flows"][0]["venue_type"] = "dribblet"
    add(
        "reject-other-type-differs",
        "an other_out whose venue_type is not its id's type",
        resign(other_kind),
        reject(invariant, **SCHEMA_COARSE),
    )
    reserved = batch(
        "reserved-kind",
        [
            _plain(
                flows=[
                    flow(
                        "reserve",
                        "other_out",
                        "binance:asset_transfer:82",
                        "1",
                        1,
                        venue_type="asset_transfer",
                    )
                ]
            )
        ],
    )
    reserved["facts"][0]["flows"][0]["venue_type"] = "withdraw"
    reserved["facts"][0]["flows"][0]["cash_flow_id"] = "binance:withdraw:82"
    add(
        "reject-other-type-reserved",
        "an other_out naming the withdrawal record type",
        resign(reserved),
        reject(invariant, **SCHEMA_COARSE),
    )
    reattest = batch("reattest-two", [_plain(0), _plain(30)])
    reattest["batch_kind"] = "reattest"
    add(
        "reject-reattest-two-windows",
        "a reattest batch with two windows",
        resign(reattest),
        reject(invariant, **SCHEMA_COARSE),
    )
    gap = batch("gap", [_plain(0), _plain(30)])
    gap["facts"][1]["coverage_from"] = "2026-12-22T00:35:00Z"
    add(
        "reject-window-gap",
        "a gap between two windows of a batch",
        resign(gap),
        reject(invariant, **SCHEMA_COARSE),
    )
    rebaseline = batch(
        "rebaseline-flows",
        [_plain(flows=[flow("reserve", "deposit", _deposit(83), "1", 1, **address())])],
    )
    rebaseline["batch_kind"] = "rebaseline"
    add(
        "reject-rebaseline-with-flows",
        "a rebaseline window with a reserve flow",
        resign(rebaseline),
        reject(invariant, **SCHEMA_COARSE),
    )
    # Review findings of revision 1.
    master_kinds = batch("deposit-refund-source", [_master_every_kind()])
    master_kinds["facts"][0]["flows"][4]["refund_source"] = "matches"
    add(
        "reject-deposit-refund-source-known",
        "a refund by deposit claiming to know its payer",
        resign(master_kinds),
        reject(schema),
    )
    mutate(
        "reject-evaluated-on-incomplete-master",
        "a master balance check evaluated on an incomplete master side",
        invariant,
        _set((*FACT, "master", "cash_flows_complete"), False),
        _set((*FACT, "master", "incomplete_reasons"), ["venue_read_failed"]),
        _set((*FACT, "master", "watermark"), None),
        coarse=True,
    )
    mutate(
        "reject-key-checked-before-window",
        "a key check made before its window's coverage_from",
        invariant,
        _set((*FACT, "key_checks", 1, "checked_at"), "2026-12-21T23:59:59Z"),
        coarse=True,
    )
    mutate(
        "reject-sandbox-venue-api",
        "a non-live batch claiming venue API evidence",
        schema,
        _set(("evidence_source",), "venue_api"),
    )
    mutate(
        "reject-seq-above-signed-64-bit",
        "a sequence number above the largest signed 64-bit integer",
        schema,
        _set(("source_seq_start",), MAX_SEQ + 1),
        _set(("source_seq_end",), MAX_SEQ + 1),
        _set((*FACT, "seq"), MAX_SEQ + 1),
    )
    repeated = batch("repeated-fact-id", [_plain(0), _plain(30)])
    repeated["facts"][1]["fact_id"] = repeated["facts"][0]["fact_id"]
    add(
        "reject-repeated-fact-id",
        "two windows of a batch with one fact_id",
        resign(repeated),
        reject(invariant, **SCHEMA_COARSE),
    )
    uid_currency = batch("uid-funding-currency", [_master_every_kind()])
    uid_currency["facts"][0]["flows"][7]["currency"] = "USDC"
    uid_currency["facts"][0]["flows"][7]["fee_currency"] = "USDC"
    add(
        "reject-uid-payout-other-currency",
        "a UID payout in another currency than its funding transfer",
        resign(uid_currency),
        reject(invariant, **SCHEMA_COARSE),
    )
    uid_early = batch("uid-funding-early", [_master_every_kind()])
    uid_early["facts"][0]["flows"][7]["funding_cash_flow_id"] = _sub(22)
    add(
        "reject-uid-payout-names-a-return",
        "a UID payout naming a return transfer as its funding",
        resign(uid_early),
        reject(invariant, **SCHEMA_COARSE),
    )
    uid_before = batch(
        "uid-funding-before",
        [
            _plain(
                flows=[
                    flow("master", "funding_in", _sub(95), "15", 4, evidence_side="master"),
                    flow(
                        "master",
                        "payout_uid_transfer",
                        _pay(95),
                        "15",
                        5,
                        funding_cash_flow_id=_sub(95),
                    ),
                ]
            )
        ],
    )
    uid_rows = uid_before["facts"][0]["flows"]
    uid_rows[0]["balance_effective_at"] = "2026-12-22T00:06:00Z"
    uid_rows.reverse()
    add(
        "reject-uid-payout-before-funding",
        "a UID payout taking effect before its funding transfer",
        resign(uid_before),
        reject(invariant, **SCHEMA_COARSE),
    )
    surrogate = raw(base).replace(
        f'"payout_sub_account":"{SCOPE.payout_sub_account}"',
        f'"payout_sub_account":"{SCOPE.payout_sub_account}\\ud800"',
        1,
    )
    if surrogate == raw(base):
        raise RuntimeError("the lone-surrogate vector did not change the batch")
    add(
        "reject-lone-surrogate",
        "a string holding a lone surrogate escape",
        surrogate,
        reject(schema, **SCHEMA_COARSE),
    )
    # Admission and signature.
    for vector_id, covers, name, item in (
        (
            "reject-wrong-master",
            "a master account other than the registered one",
            "payout_master_account",
            "other.master@example.invalid",
        ),
        (
            "reject-wrong-account",
            "an account_id other than the registered one",
            "account_id",
            "80000000-0000-4000-8000-0000000000ff",
        ),
        (
            "reject-wrong-reserve-key",
            "a reserve read key other than the registered one",
            "reserve_read_key_fp",
            "2" * 64,
        ),
    ):
        edits = [_set((name,), item)]
        if name == "reserve_read_key_fp":
            edits.append(_set((*FACT, "key_checks", 0, "key_fp"), item))
        add(
            vector_id,
            covers,
            _mutated(_edits(*edits)),
            reject("registration_mismatch", "admission"),
        )
    stranger = copy.deepcopy(base)
    stranger["key_id"] = other.key_id
    add(
        "reject-unregistered-signing-key",
        "a batch signed by a key not registered for it",
        resign(stranger, signer=other),
        reject("registration_mismatch", "admission"),
    )
    forged = resign(copy.deepcopy(base), signer=other)
    add(
        "reject-signature-other-key",
        "the registered key_id over another key's signature",
        forged,
        reject("signature_invalid", "verify"),
    )
    flipped = copy.deepcopy(base)
    flipped["signature"] = ("B" if flipped["signature"][0] == "A" else "A") + flipped["signature"][
        1:
    ]
    add(
        "reject-signature-flipped",
        "a signature with one character changed",
        flipped,
        reject("signature_invalid", "verify"),
    )
    add(
        "reject-signature-scalar-unreduced",
        "a signature whose scalar is S + L",
        _unreduced(base),
        reject("signature_invalid", "verify"),
    )
    altered = copy.deepcopy(base)
    altered["emitted_at"] = "2026-12-22T02:30:06Z"
    add(
        "reject-header-changed-after-signing",
        "a header changed after it was signed",
        altered,
        reject("signature_invalid", "verify"),
    )
    return vectors


def _unreduced(value: Mapping[str, Any]) -> dict[str, Any]:
    order = 2**252 + 27742317777372353535851937790883648493
    result = copy.deepcopy(dict(value))
    signature = base64.urlsafe_b64decode(result["signature"] + "==")
    scalar = int.from_bytes(signature[32:], "little") + order
    if scalar >= 2**256:
        raise RuntimeError("the test signature's scalar cannot be shifted by the group order")
    forged = signature[:32] + scalar.to_bytes(32, "little")
    result["signature"] = base64.urlsafe_b64encode(forged).rstrip(b"=").decode("ascii")
    return result


def consumer_verdict(raw_text: str, held: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Decode, admit and verify one batch as a consumer does, without stream state."""

    held = held or registration()
    try:
        value = decode_payout_account_fact_batch(raw_text)
        check_registration(value, held)
        verify_payout_account_fact_signature(value, bytes.fromhex(held["public_key_hex"]))
    except PayoutAccountFactContractError as exc:
        return {"outcome": "reject", "error_class": exc.error_class, "stage": exc.stage}
    return accept(value)


def vectors() -> list[dict[str, Any]]:
    result = []
    for vector_id, covers, value in _accepted_vectors():
        result.append(
            {
                "id": vector_id,
                "origin": "producer-canonical",
                "covers": [covers],
                "raw": raw(value),
                "expected": accept(value),
            }
        )
    for vector_id, covers, value, expected in _rejected_vectors():
        text = value if isinstance(value, str) else raw(value)
        verdict = consumer_verdict(text)
        stripped = {key: item for key, item in expected.items() if key != "schema_outcome"}
        if verdict != stripped:
            raise RuntimeError(f"{vector_id}: the producer reaches {verdict}, not {stripped}")
        result.append(
            {
                "id": vector_id,
                "origin": "mutation",
                "covers": [covers],
                "raw": text,
                "expected": expected,
            }
        )
    for vector in result:
        if (
            vector["expected"]["outcome"] == "accept"
            and consumer_verdict(vector["raw"]) != (vector["expected"])
        ):
            live = consumer_verdict(vector["raw"], registration(LIVE_SCOPE))
            if live != vector["expected"]:
                raise RuntimeError(f"{vector['id']}: the producer refuses its own batch")
            vector["registration"] = "live"
    return result


def vector_document() -> dict[str, Any]:
    signer = identity()
    return {
        "vector_set_version": 1,
        "contract_id": CONTRACT_ID,
        "contract_revision": CONTRACT_REVISION,
        "canonicalization": CANONICALIZATION,
        "digest": "sha256-hex",
        "signature": SIGNATURE_RULE,
        "error_classes": list(ERROR_CLASSES),
        "error_class_definitions": ERROR_CLASS_DEFINITIONS,
        "stages": STAGES,
        "stage_order": list(STAGES),
        "schema_outcome": SCHEMA_OUTCOME,
        "test_only": True,
        "test_signing_seed_hex": TEST_SIGNING_SEED.hex(),
        "test_public_key_hex": signer.public_key_bytes.hex(),
        "test_key_id": signer.key_id,
        "registrations": {
            "default": registration(),
            "live": registration(LIVE_SCOPE),
        },
        "registration_rule": (
            "each vector is admitted against registrations.default unless it names another"
        ),
        "vectors": vectors(),
    }


# ---- reference stream fold and sequences ------------------------------------

ALLOWED_UPGRADES = (
    "venue_status from pending to any terminal status",
    "external_reference from null to a value",
    "network from null to a value",
)


def flow_version(previous: Mapping[str, Any] | None, current: Mapping[str, Any]) -> str:
    """new, same, upgrade or conflict, comparing everything but the late flag."""

    if previous is None:
        return "new"
    before = {key: value for key, value in previous.items() if key != "late"}
    after = {key: value for key, value in current.items() if key != "late"}
    if before == after:
        return "same"
    for key in set(before) | set(after):
        old, new = before.get(key), after.get(key)
        if old == new:
            continue
        if key == "venue_status" and old == "pending" and new != "pending":
            continue
        if key in {"external_reference", "network"} and old is None and new is not None:
            continue
        return "conflict"
    return "upgrade"


@dataclass
class StreamState:
    next_seq: int = 1
    covered_through: str | None = None
    halted: bool = False
    batches: dict[str, str] = field(default_factory=dict)
    numbers: dict[int, str] = field(default_factory=dict)
    flows: dict[str, dict[str, Any]] = field(default_factory=dict)


def fold(state: StreamState, raw_text: str) -> dict[str, Any]:
    """Apply one batch to the stream's state and return what the consumer concludes."""

    verdict = consumer_verdict(raw_text)

    def outcome(kind: str, **extra: Any) -> dict[str, Any]:
        result = {"outcome": kind, **extra}
        result["next_source_seq"] = state.next_seq
        result["covered_through"] = state.covered_through
        return result

    if verdict["outcome"] == "reject":
        return outcome("reject", error_class=verdict["error_class"], stage=verdict["stage"])
    value = json.loads(raw_text)
    digest = value["payload_digest"]
    if state.halted:
        return outcome("reject", error_class="stream_halted", stage="sequence")
    known = state.batches.get(value["batch_id"])
    if known is not None:
        if known == digest:
            return outcome("duplicate")
        return outcome("reject", error_class="batch_id_conflict", stage="sequence", flags=["alert"])
    start = value["source_seq_start"]
    if start < state.next_seq:
        if any(state.numbers.get(n) != digest for n in range(start, value["source_seq_end"] + 1)):
            state.halted = True
            return outcome(
                "reject",
                error_class="sequence_conflict",
                stage="sequence",
                flags=["suspected_key_compromise", "stream_halted"],
            )
        return outcome("duplicate")
    if start > state.next_seq:
        return outcome("reject", error_class="sequence_gap", stage="sequence")
    first = value["facts"][0]["coverage_from"]
    if state.covered_through is not None:
        begin = parse_timestamp(first, "coverage_from")
        through = parse_timestamp(state.covered_through, "covered_through")
        fits = begin <= through if value["batch_kind"] == "reattest" else begin == through
        if not fits:
            return outcome("reject", error_class="coverage_discontinuity", stage="sequence")
    versions: dict[str, str] = {}
    flags: list[str] = []
    for fact in value["facts"]:
        for row in fact["flows"]:
            key = f"{row['side']}:{row['cash_flow_id']}"
            version = flow_version(state.flows.get(key), row)
            versions[key] = version
            if version == "conflict":
                flags.append("conflict_version")
            if version != "same":
                state.flows[key] = row
    state.batches[value["batch_id"]] = digest
    for number in range(start, value["source_seq_end"] + 1):
        state.numbers[number] = digest
    state.next_seq = value["source_seq_end"] + 1
    state.covered_through = value["facts"][-1]["observed_through"]
    result = outcome("accept", flow_versions=versions)
    if flags:
        result["flags"] = sorted(set(flags))
    return result


def _sequence(sequence_id: str, covers: str, batches: Sequence[dict[str, Any] | str]):
    state = StreamState()
    steps = []
    for item in batches:
        text = item if isinstance(item, str) else raw(item)
        steps.append({"raw": text, "expected": fold(state, text)})
    return {"id": sequence_id, "covers": [covers], "steps": steps}


def _payout_row(minute: float, status: str, external: str | None = None, **extra: Any):
    return flow(
        "master",
        "payout_withdrawal",
        _withdraw(91),
        "60",
        minute,
        fee="1",
        venue_status=status,
        payout_tag="pt000000000000000000000000000091",
        **address(external_reference=external),
        **extra,
    )


def sequences() -> list[dict[str, Any]]:
    def regular(
        name: str, start: float, seq: int, flows=(), opening: str = "3100", **options: Any
    ) -> dict[str, Any]:
        spec = _plain(start, flows=list(flows), opening={USDT: opening})
        return batch(name, [spec], seq=seq, **options)

    one = regular("seq-1", 0, 1)
    two = regular("seq-2", 30, 2)
    three = regular("seq-3", 60, 3)
    rival = regular(
        "seq-2-rival", 30, 2, flows=[flow("reserve", "deposit", _deposit(92), "1", 35, **address())]
    )
    reused = copy.deepcopy(two)
    reused["batch_id"] = one["batch_id"]
    resign(reused)
    bad_signature = copy.deepcopy(two)
    bad_signature["batch_id"] = str(_batch_id("seq-2-bad"))
    resign(bad_signature, signer=other_identity())
    gap = batch("seq-2-gap", [_plain(35)], seq=2)
    pending = regular(
        "pending",
        0,
        1,
        flows=[
            flow("reserve", "funding_out", _sub(91), "61", 4),
            flow("master", "funding_in", _sub(91), "61", 4, evidence_side="master"),
            _payout_row(5, "pending"),
        ],
    )
    settled = regular(
        "settled", 30, 2, flows=[_payout_row(5, "succeeded", "b" * 64)], opening="3039"
    )
    again = regular("again", 60, 3, flows=[_payout_row(5, "succeeded", "b" * 64)], opening="3039")
    paid = regular("paid", 0, 1, flows=[_payout_row(5, "succeeded", "c" * 64)])
    reverted = regular(
        "reverted",
        30,
        2,
        flows=[
            _payout_row(5, "canceled", "c" * 64),
            flow("master", "withdrawal_refund", _withdraw(91) + ":refund", "61", 31),
        ],
    )
    rebaseline = batch(
        "rebaseline-seq", [_plain(30, closing={USDT: "3100"})], seq=2, kind="rebaseline"
    )
    after = regular("after-rebaseline", 60, 3)
    reattest = batch("reattest-seq", [_plain(start=30, end=180)], seq=3, kind="reattest")
    return [
        _sequence("contiguous-windows", "two batches continue one stream", [one, two]),
        _sequence(
            "replay-is-a-no-op", "the same batch delivered again changes nothing", [one, one]
        ),
        _sequence(
            "batch-id-reused", "a batch_id accepted before, with other content", [one, reused]
        ),
        _sequence(
            "gap-then-fill",
            "a later number waits until the missing one arrives",
            [one, three, two, three],
        ),
        _sequence(
            "refused-batch-keeps-its-number",
            "a refused batch does not consume its number; a new batch_id takes it",
            [one, bad_signature, two],
        ),
        _sequence(
            "same-number-other-digest-halts",
            "a second admitted batch at a taken number halts the stream",
            [one, two, rival, three],
        ),
        _sequence(
            "coverage-gap-refused",
            "a window that does not start where the last ended",
            [one, gap, two],
        ),
        _sequence(
            "pending-payout-settles",
            "a pending payout upgraded to succeeded with its hash, then repeated",
            [pending, settled, again],
        ),
        _sequence(
            "terminal-status-changed",
            "a succeeded payout later reported canceled is a conflict version",
            [paid, reverted],
        ),
        _sequence(
            "rebaseline-shares-the-stream",
            "a rebaseline and the regular windows after it take consecutive numbers",
            [one, rebaseline, after],
        ),
        _sequence(
            "reattest-rereads-a-range",
            "a reattest window may start at an earlier valid window's end",
            [one, two, reattest],
        ),
    ]


SEQUENCE_KEYS = {
    "outcome": "accept, duplicate (nothing changes) or reject",
    "error_class": "for a reject, the class the consumer reports",
    "stage": "for a reject, the stage that decides it",
    "next_source_seq": "the stream's next expected number after the step",
    "covered_through": "the observed_through of the last accepted window after the step",
    "flow_versions": (
        "for an accepted batch, per side:cash_flow_id, new, same, upgrade (an allowed one-way "
        "change) or conflict (any other change: kept as a conflict version, the stream goes on)"
    ),
    "flags": "marks the consumer raises: alert, conflict_version, suspected_key_compromise, "
    "stream_halted",
}


def sequence_document() -> dict[str, Any]:
    return {
        "sequence_set_version": 1,
        "contract_id": CONTRACT_ID,
        "contract_revision": CONTRACT_REVISION,
        "stream": "every step is one signed batch on one stream key, in order, from an empty "
        "stream; each sequence starts again from an empty stream",
        "stream_key_fields": list(STREAM_KEY_FIELDS),
        "registration": "the vectors' registrations.default",
        "expected_keys": SEQUENCE_KEYS,
        "fold_rules": [
            "decode, admission and verify run first; a batch they refuse leaves the stream "
            "as it was and does not consume its number",
            "a batch_id already accepted is a no-op with the same payload digest and a "
            "batch_id_conflict with another",
            "a batch starting at a number already accepted with another digest is a "
            "sequence_conflict: the key is suspected compromised and every later batch on "
            "the stream is refused until people act",
            "a batch starting after the next number is a sequence_gap and waits",
            "a regular or rebaseline batch starts at the last accepted observed_through; a "
            "reattest batch starts at or before it, at the end of the last valid window, "
            "which only the consumer's revocation state names",
            "a flow already seen on its side is compared without its late flag; allowed "
            "one-way changes: " + "; ".join(ALLOWED_UPGRADES),
        ],
        "test_only": True,
        "sequences": sequences(),
    }


# ---- assets -----------------------------------------------------------------


def build_assets() -> dict[Path, bytes]:
    golden = golden_batch()
    vectors_document = vector_document()
    kinds_seen = {
        (row["side"], row["kind"])
        for vector in vectors_document["vectors"]
        if vector["expected"]["outcome"] == "accept"
        for fact in json.loads(vector["raw"])["facts"]
        for row in fact["flows"]
    }
    every_kind = {(side, kind) for side, kinds in FLOW_KINDS.items() for kind in kinds}
    if kinds_seen != every_kind:
        raise RuntimeError(f"accepted vectors miss flow kinds {sorted(every_kind - kinds_seen)}")
    objects = {
        SCHEMA_PATH: payout_account_fact_batch_schema(),
        GOLDEN_PATH: golden,
        SIGNING_PREIMAGE_PATH: signing_vector(golden),
        VECTORS_PATH: vectors_document,
        SEQUENCES_PATH: sequence_document(),
    }
    assets: dict[Path, bytes] = {path: _pretty(value) for path, value in objects.items()}
    roles = {
        SCHEMA_PATH: "payout_account_fact_batch_schema",
        GOLDEN_PATH: "payout_account_fact_batch_golden",
        SIGNING_PREIMAGE_PATH: "payout_account_fact_signing_preimage_golden",
        VECTORS_PATH: "payout_account_fact_conformance_vectors",
        SEQUENCES_PATH: "payout_account_fact_conformance_sequences",
    }
    index = {
        "asset_index_schema_version": 1,
        "authority_coordinate": AUTHORITY_COORDINATE,
        "status": "CANONICAL_V1_REVISABLE_PENDING_VENUE_VERIFICATION",
        "contract_id": CONTRACT_ID,
        "contract_revision": CONTRACT_REVISION,
        "consumer_ready": False,
        "producer_ready": False,
        "live_ready": False,
        "runtime_evidence": False,
        "open_blockers": [
            "venue_verification_of_pending_fields",
            "collector_not_built",
            "consumer_acceptance",
        ],
        "canonicalization": CANONICALIZATION,
        "signature": SIGNATURE_RULE,
        "signing_domain_base64": base64.b64encode(SIGNING_DOMAIN).decode("ascii"),
        "signing_header_fields": list(SIGNING_HEADER_FIELDS),
        "signing_header_excluded_batch_fields": list(SIGNING_EXCLUDED_FIELDS),
        "signing_preimage_formula": "DOMAIN || canonical_json(header)",
        "subject_template": SUBJECT_TEMPLATE,
        "golden_subject": payout_account_fact_subject(golden["tenant_id"], golden["trading_mode"]),
        "stream_key_fields": list(STREAM_KEY_FIELDS),
        "flow_kinds": {side: list(kinds) for side, kinds in FLOW_KINDS.items()},
        "rules": list(BATCH_RULES),
        "pending_verification": [dict(entry) for entry in PENDING_VERIFICATION],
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
    assets[INDEX_PATH] = _pretty(index)
    for path, payload in tuple(assets.items()):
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
            print(f"PayoutAccountFact asset differs: {relative}", file=sys.stderr)
        return 1
    if args.check:
        print("PayoutAccountFact V1 authority assets are exact")
    else:
        print("generated PayoutAccountFact V1 authority assets")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
