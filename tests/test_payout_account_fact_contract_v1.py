"""The PayoutAccountFactBatch V1 contract: builders, decode checks and published assets."""

from __future__ import annotations

import base64
import json
import re
import runpy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from jsonschema import Draft202012Validator

from custos.core import payout_account_fact as contract
from custos.core.payout_account_fact import (
    KeyCheck,
    MasterBalanceCheck,
    PayoutAccountFactContractError,
    PayoutAccountFlow,
    decode_payout_account_fact_batch,
    key_restrictions_conform,
    ledger_window_fact,
    render_decimal,
    signing_preimage,
    verify_payout_account_fact_signature,
)

ROOT = Path(__file__).resolve().parents[1]
GENERATOR = runpy.run_path(
    str(ROOT / "scripts/generate_payout_account_fact_contract.py"),
    run_name="payout_account_fact_contract_test",
)
SCHEMA = json.loads(
    (ROOT / "docs/gateway-contract/v1/payout_account_fact_batch_v1.schema.json").read_text(
        encoding="utf-8"
    )
)
VALIDATOR = Draft202012Validator(SCHEMA)
GOLDEN = json.loads(
    (ROOT / "docs/authority/payout-account-fact-golden-v1.json").read_text(encoding="utf-8")
)
PREIMAGE = json.loads(
    (ROOT / "docs/authority/payout-account-fact-signing-preimage-golden-v1.json").read_text(
        encoding="utf-8"
    )
)
VECTORS = json.loads(
    (ROOT / "docs/authority/conformance/payout-account-fact-batch-v1.vectors.json").read_text(
        encoding="utf-8"
    )
)
SEQUENCES = json.loads(
    (ROOT / "docs/authority/conformance/payout-account-fact-batch-v1.sequences.json").read_text(
        encoding="utf-8"
    )
)
INDEX = json.loads(
    (ROOT / "docs/authority/payout-account-fact-contract-assets-v1.json").read_text(
        encoding="utf-8"
    )
)
REVISIONS = json.loads(
    (ROOT / "docs/authority/contract-revisions-v1.json").read_text(encoding="utf-8")
)
T0 = datetime(2026, 12, 22, tzinfo=UTC)


def _registration(vector: dict[str, Any]) -> dict[str, Any]:
    return VECTORS["registrations"][vector.get("registration", "default")]


# ---- published assets -------------------------------------------------------


def test_assets_are_exactly_what_the_generator_writes() -> None:
    for relative, payload in GENERATOR["build_assets"]().items():
        assert (ROOT / relative).read_bytes() == payload, relative


def test_every_asset_names_the_contract_and_its_revision() -> None:
    assert SCHEMA["x-contract-id"] == contract.CONTRACT_ID
    assert SCHEMA["x-contract-revision"] == contract.CONTRACT_REVISION == 1
    for document in (VECTORS, SEQUENCES, INDEX):
        assert document["contract_id"] == contract.CONTRACT_ID
        assert document["contract_revision"] == contract.CONTRACT_REVISION
    entry = REVISIONS["contracts"][contract.CONTRACT_ID]
    assert entry["revision"] == 1
    assert entry["sequences_sha256"] is not None
    listed = {asset["path"] for asset in entry["assets"]}
    assert {asset["path"] for asset in INDEX["assets"]} <= listed | {
        "docs/authority/payout-account-fact-contract-assets-v1.json"
    }


def test_the_signing_contract_is_the_one_the_consumer_expects() -> None:
    invariants = SCHEMA["x-custos-invariants"]
    assert base64.b64decode(invariants["signing_domain_base64"]) == (
        b"CRUCIBLE-PAYOUT-ACCOUNT-FACT-BATCH-V1\0"
    )
    assert invariants["subject"] == "crucible.payout_account.fact.v1.{tenant_id}.{trading_mode}"
    assert invariants["stream_key_fields"] == ["tenant_id", "trading_mode", "account_id", "key_id"]
    assert invariants["canonicalization"] == "utf8-json-sort-keys-compact-v1"
    assert "verify_strict" in invariants["signature"]
    assert invariants["signing_header_fields"] == list(contract.SIGNING_HEADER_FIELDS)
    assert set(SCHEMA["required"]) == {*contract.SIGNING_HEADER_FIELDS, "facts", "signature"}


def test_the_golden_batch_is_valid_and_signed_by_the_test_key() -> None:
    VALIDATOR.validate(GOLDEN)
    decoded = decode_payout_account_fact_batch(json.dumps(GOLDEN))
    public_key = bytes.fromhex(VECTORS["test_public_key_hex"])
    verify_payout_account_fact_signature(decoded, public_key)
    assert GOLDEN["key_id"] == VECTORS["test_key_id"]
    kinds = {(row["side"], row["kind"]) for fact in GOLDEN["facts"] for row in fact["flows"]}
    assert ("master", "payout_uid_transfer") in kinds
    assert ("master", "payout_withdrawal") in kinds


def test_the_signing_preimage_vector_reproduces() -> None:
    header = PREIMAGE["header"]
    canonical = contract.canonical_json_bytes(header)
    assert base64.b64decode(PREIMAGE["canonical_header_json_base64"]) == canonical
    preimage = base64.b64decode(PREIMAGE["signing_preimage_base64"])
    assert preimage == contract.SIGNING_DOMAIN + canonical == signing_preimage(GOLDEN)
    assert PREIMAGE["subject"] == "crucible.payout_account.fact.v1.acme.sandbox"
    assert PREIMAGE["stream_key"] == (f"acme:sandbox:{GOLDEN['account_id']}:{GOLDEN['key_id']}")
    assert PREIMAGE["synthetic_signature"]["signature_base64url_unpadded"] == GOLDEN["signature"]


def test_the_pending_fields_are_listed_and_marked_in_the_schema() -> None:
    waits = {entry["waits_on"] for entry in INDEX["pending_verification"]}
    assert {"T2", "T3", "T4", "T5", "T6", "T8", "decision"} <= {
        part.strip() for item in waits for part in item.split(",")
    }
    text = json.dumps(SCHEMA)
    for verification in ("T2", "T3", "T4", "T5", "T6", "T8"):
        assert re.search(rf"venue verification (?:T[0-9], )*{verification}\b", text), verification
    assert "a pending decision" in text
    defs = SCHEMA["$defs"]
    assert "T2" in defs["flow_master_funding_in"]["properties"]["cash_flow_id"]["description"]
    assert "T3" in defs["flow_master_payout_withdrawal"]["properties"]["payout_tag"]["description"]
    assert (
        "T3"
        in defs["flow_master_payout_withdrawal"]["properties"]["balance_effective_at"][
            "description"
        ]
    )
    assert "T6" in SCHEMA["properties"]["payout_master_account"]["description"]
    window = defs["fact_payout_account_ledger_window"]["properties"]
    check = window["master"]["properties"]["balance_check"]["properties"]
    assert "decision" in check["balance_within_idle_cap"]["description"]


def test_the_contract_reports_no_beneficiary_and_no_master_balance() -> None:
    forbidden = ("uid", "address", "receiver", "payer", "recipient", "beneficiary", "email")

    def names(node: Any) -> set[str]:
        found: set[str] = set()
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "properties" and isinstance(value, dict):
                    found |= set(value)
                found |= names(value)
        elif isinstance(node, list):
            for item in node:
                found |= names(item)
        return found

    for name in names(SCHEMA):
        assert not any(word in name.lower() for word in forbidden), name
    master = SCHEMA["$defs"]["fact_payout_account_ledger_window"]["properties"]["master"]
    assert set(master["properties"]) == {
        "cash_flows_complete",
        "incomplete_reasons",
        "flows_count",
        "watermark",
        "content_digest",
        "balance_check",
    }


# ---- conformance vectors ----------------------------------------------------


@pytest.mark.parametrize("vector", VECTORS["vectors"], ids=lambda vector: vector["id"])
def test_every_vector_meets_the_published_schema_as_expected(vector: dict[str, Any]) -> None:
    expected = vector["expected"]
    try:
        value = json.loads(vector["raw"])
    except ValueError:
        pytest.fail("vector raw is not JSON")
    schema_valid = VALIDATOR.is_valid(value)
    if expected["outcome"] == "accept" or expected.get("stage") != "decode":
        assert schema_valid
    elif expected.get("schema_outcome") == "accept":
        assert schema_valid
    else:
        assert not schema_valid


@pytest.mark.parametrize("vector", VECTORS["vectors"], ids=lambda vector: vector["id"])
def test_the_producer_reaches_every_vector_verdict(vector: dict[str, Any]) -> None:
    expected = {key: value for key, value in vector["expected"].items() if key != "schema_outcome"}
    assert GENERATOR["consumer_verdict"](vector["raw"], _registration(vector)) == expected


def test_every_refusal_names_a_defined_class_and_stage() -> None:
    for vector in VECTORS["vectors"]:
        expected = vector["expected"]
        if expected["outcome"] == "reject":
            assert expected["error_class"] in VECTORS["error_classes"]
            assert expected["stage"] in VECTORS["stages"]
    classes = {vector["expected"].get("error_class") for vector in VECTORS["vectors"]}
    assert {
        "schema_violation",
        "binary_float",
        "non_canonical_decimal",
        "decimal_out_of_range",
        "digest_mismatch",
        "invariant_violation",
        "registration_mismatch",
        "signature_invalid",
    } <= classes


def test_accepted_vectors_cover_every_flow_kind() -> None:
    seen = {
        (row["side"], row["kind"])
        for vector in VECTORS["vectors"]
        if vector["expected"]["outcome"] == "accept"
        for fact in json.loads(vector["raw"])["facts"]
        for row in fact["flows"]
    }
    assert seen == {(side, kind) for side, kinds in contract.FLOW_KINDS.items() for kind in kinds}


def test_the_vectors_test_key_is_not_the_runner_fact_test_key() -> None:
    runner = json.loads(
        (ROOT / "docs/authority/conformance/runner-fact-batch-v1.vectors.json").read_text(
            encoding="utf-8"
        )
    )
    assert runner["test_public_key_hex"] != VECTORS["test_public_key_hex"]


# ---- conformance sequences --------------------------------------------------


def _sequence(sequence_id: str) -> list[dict[str, Any]]:
    for sequence in SEQUENCES["sequences"]:
        if sequence["id"] == sequence_id:
            return [step["expected"] for step in sequence["steps"]]
    raise AssertionError(sequence_id)


def test_sequences_fold_to_their_expectations() -> None:
    for sequence in SEQUENCES["sequences"]:
        state = GENERATOR["StreamState"]()
        for step in sequence["steps"]:
            assert GENERATOR["fold"](state, step["raw"]) == step["expected"], sequence["id"]


def test_sequences_use_only_documented_expectations() -> None:
    for sequence in SEQUENCES["sequences"]:
        for step in sequence["steps"]:
            assert set(step["expected"]) <= set(SEQUENCES["expected_keys"])


def test_a_second_digest_at_a_taken_number_halts_the_stream() -> None:
    steps = _sequence("same-number-other-digest-halts")
    assert [step["outcome"] for step in steps] == ["accept", "accept", "reject", "reject"]
    assert steps[2]["error_class"] == "sequence_conflict"
    assert "suspected_key_compromise" in steps[2]["flags"]
    assert steps[3]["error_class"] == "stream_halted"


def test_a_refused_batch_does_not_consume_its_number() -> None:
    steps = _sequence("refused-batch-keeps-its-number")
    assert steps[1]["error_class"] == "signature_invalid"
    assert steps[1]["next_source_seq"] == 2
    assert steps[2] == {**steps[2], "outcome": "accept", "next_source_seq": 3}


def test_flow_versions_change_one_way_and_conflicts_are_kept() -> None:
    settles = _sequence("pending-payout-settles")
    key = next(iter(settles[1]["flow_versions"]))
    assert [step["flow_versions"][key] for step in settles] == ["new", "upgrade", "same"]
    changed = _sequence("terminal-status-changed")
    assert changed[1]["outcome"] == "accept"
    assert changed[1]["flags"] == ["conflict_version"]


def test_rebaseline_and_reattest_continue_the_same_stream() -> None:
    assert [step["next_source_seq"] for step in _sequence("rebaseline-shares-the-stream")] == [
        2,
        3,
        4,
    ]
    reattest = _sequence("reattest-rereads-a-range")
    assert reattest[2]["outcome"] == "accept"
    assert reattest[2]["covered_through"] == "2026-12-22T03:00:00Z"


# ---- producer builders ------------------------------------------------------


def _checks(**master: Any) -> tuple[KeyCheck, KeyCheck]:
    answer = dict(GENERATOR["READ_ONLY_RESTRICTIONS"])
    return (
        KeyCheck("reserve_read", "a" * 64, T0, answer),
        KeyCheck("master_read", "b" * 64, T0, {**answer, **master}),
    )


def _flow(**overrides: Any) -> PayoutAccountFlow:
    values: dict[str, Any] = {
        "side": "reserve",
        "kind": "funding_out",
        "cash_flow_id": "binance:sub_transfer:1",
        "amount": Decimal("1.50"),
        "currency": "USDT",
        "fee": Decimal("0"),
        "fee_currency": "USDT",
        "balance_effective_at": T0 - timedelta(minutes=1),
        "venue_status": "succeeded",
    }
    values.update(overrides)
    return PayoutAccountFlow(**values)


def _window(**overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "fact_id": UUID("90000000-0000-4000-8000-000000000001"),
        "coverage_from": T0,
        "observed_through": T0 + timedelta(minutes=30),
        "flows": [_flow()],
        "key_checks": _checks(),
        "reserve_opening_balances": {"USDT": Decimal("10")},
        "reserve_closing_balances": {"USDT": Decimal("8.5")},
        "reserve_other_wallets_zero": True,
        "reserve_watermark": T0 + timedelta(hours=3),
        "master_watermark": T0 + timedelta(hours=3),
    }
    values.update(overrides)
    return ledger_window_fact(**values)


def test_the_window_builder_derives_late_counts_and_digests() -> None:
    fact = _window()
    row = fact["flows"][0]
    assert row["late"] is True
    assert row["amount"] == "1.5"
    assert fact["reserve"]["flows_count"] == 1
    assert fact["master"]["flows_count"] == 0
    assert fact["reserve"]["content_digest"] == contract.side_content_digest(
        fact["flows"], "reserve"
    )


def test_an_overprivileged_key_makes_its_side_incomplete() -> None:
    fact = _window(key_checks=_checks(enableWithdrawals=True))
    assert fact["key_checks"][1]["outcome"] == "nonconforming"
    assert fact["master"]["cash_flows_complete"] is False
    assert fact["master"]["incomplete_reasons"] == ["key_nonconforming"]
    assert fact["reserve"]["cash_flows_complete"] is True


def test_a_read_only_key_has_only_reading_and_the_ip_restriction() -> None:
    answer = dict(GENERATOR["READ_ONLY_RESTRICTIONS"])
    assert key_restrictions_conform(answer)
    assert not key_restrictions_conform({**answer, "ipRestrict": False})
    assert not key_restrictions_conform({**answer, "enableFixReadOnly": True})
    assert not key_restrictions_conform({**answer, "someNewSwitch": True})
    assert key_restrictions_conform({**answer, "tradingAuthorityExpirationTime": 0})
    del answer["permitsUniversalTransfer"]
    assert not key_restrictions_conform(answer)


def test_the_builder_refuses_a_kind_on_the_wrong_side_or_identifier() -> None:
    with pytest.raises(PayoutAccountFactContractError):
        _window(flows=[_flow(side="master")])
    with pytest.raises(PayoutAccountFactContractError):
        _window(flows=[_flow(cash_flow_id="binance:withdraw:1")])


def test_a_balance_check_reports_only_booleans() -> None:
    check = MasterBalanceCheck(
        status="evaluated",
        pass_through_cutoff=T0,
        balance_not_below_pass_through=False,
        balance_within_idle_cap=True,
        idle_cap=Decimal("100.0"),
    ).wire()
    assert check == {
        "status": "evaluated",
        "pass_through_cutoff": "2026-12-22T00:00:00Z",
        "balance_not_below_pass_through": False,
        "balance_within_idle_cap": True,
        "idle_cap": "100",
    }


@pytest.mark.parametrize(
    ("value", "text"),
    [("1.50", "1.5"), ("1E+2", "100"), ("-0", "0"), ("0.000001", "0.000001")],
)
def test_decimals_are_written_in_one_spelling(value: str, text: str) -> None:
    assert render_decimal(Decimal(value)) == text


def test_a_signed_batch_carries_the_test_marker_off_live_only() -> None:
    sandbox = GENERATOR["batch"]("marker-sandbox", [GENERATOR["_plain"]()])
    live = GENERATOR["batch"]("marker-live", [GENERATOR["_plain"]()], scope=GENERATOR["LIVE_SCOPE"])
    assert (sandbox["test_marker"], sandbox["evidence_source"]) == (True, "recorded")
    assert (live["test_marker"], live["evidence_source"]) == (False, "venue_api")
    assert contract.payout_account_fact_subject("acme", "live") == (
        "crucible.payout_account.fact.v1.acme.live"
    )
