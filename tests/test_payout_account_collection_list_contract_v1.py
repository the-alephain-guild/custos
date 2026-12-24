"""The PayoutAccountCollectionList V1 contract: the list the observer reads each window."""

from __future__ import annotations

import json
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
    CollectionListScope,
    ListedPassThrough,
    ListedPayoutFunding,
    ListedReversalRefund,
    PayoutAccountFactContractError,
    decode_payout_account_collection_list,
    payout_account_collection_list,
)

ROOT = Path(__file__).resolve().parents[1]
GENERATOR = runpy.run_path(
    str(ROOT / "scripts/generate_payout_account_fact_contract.py"),
    run_name="payout_account_collection_list_contract_test",
)


def _load(relative: str) -> Any:
    return json.loads((ROOT / relative).read_text(encoding="utf-8"))


SCHEMA = _load("docs/gateway-contract/v1/payout_account_collection_list_v1.schema.json")
GOLDEN_BYTES = (ROOT / "docs/authority/payout-account-collection-list-golden-v1.json").read_bytes()
VECTORS = _load("docs/authority/conformance/payout-account-collection-list-v1.vectors.json")
BATCH_GOLDEN = _load("docs/authority/payout-account-fact-golden-v1.json")
INDEX = _load("docs/authority/payout-account-fact-contract-assets-v1.json")
REVISIONS = _load("docs/authority/contract-revisions-v1.json")
VALIDATOR = contract.collection_list_schema_validator()
T0 = datetime(2026, 12, 22, tzinfo=UTC)
SCOPE = CollectionListScope(
    tenant_id="acme", trading_mode="sandbox", account_id=UUID(int=1, version=4)
)


def _request(vector: dict[str, Any]) -> dict[str, Any]:
    return VECTORS["requests"][vector.get("request", "default")]


# ---- published assets -------------------------------------------------------


def test_the_list_names_its_contract_its_companion_and_its_revision() -> None:
    assert SCHEMA["x-contract-id"] == contract.COLLECTION_LIST_CONTRACT_ID
    assert SCHEMA["x-contract-revision"] == contract.COLLECTION_LIST_CONTRACT_REVISION == 1
    assert SCHEMA["x-custos-invariants"]["companion_contract"] == contract.CONTRACT_ID
    assert VECTORS["contract_id"] == contract.COLLECTION_LIST_CONTRACT_ID
    assert VECTORS["contract_revision"] == 1
    assert VECTORS["companion_contract_id"] == contract.CONTRACT_ID
    entry = REVISIONS["contracts"][contract.COLLECTION_LIST_CONTRACT_ID]
    assert entry["revision"] == 1
    listed = {asset["path"] for asset in entry["assets"]}
    assert {asset["path"] for asset in INDEX["collection_list"]["assets"]} <= listed
    assert INDEX["collection_list"]["contract_id"] == contract.COLLECTION_LIST_CONTRACT_ID


def test_the_list_is_not_signed_under_this_contract() -> None:
    assert "signature" not in SCHEMA["properties"]
    assert "signed read interface" in SCHEMA["x-custos-invariants"]["signature"]


def test_the_golden_list_is_its_own_canonical_json() -> None:
    value = decode_payout_account_collection_list(GOLDEN_BYTES)
    assert contract.canonical_json_bytes(value) == GOLDEN_BYTES
    golden = next(v for v in VECTORS["vectors"] if v["id"] == "accept-list-golden")
    assert golden["raw"].encode("utf-8") == GOLDEN_BYTES


def test_the_golden_list_feeds_the_golden_batch_window() -> None:
    value = json.loads(GOLDEN_BYTES)
    fact = BATCH_GOLDEN["facts"][1]
    assert value["window"] == {
        "coverage_from": fact["coverage_from"],
        "observed_through": fact["observed_through"],
    }
    uid_rows = [row for row in fact["flows"] if row["kind"] == "payout_uid_transfer"]
    assert [
        {
            "funding_cash_flow_id": row["funding_cash_flow_id"],
            "payout_amount": row["amount"],
            "currency": row["currency"],
        }
        for row in uid_rows
    ] == value["untagged_payout_fundings"]
    check = fact["master"]["balance_check"]
    assert check["pass_through_cutoff"] == value["pass_through"]["cutoff"]
    assert check["idle_cap"] == value["pass_through"]["idle_cap"]


def test_the_list_names_no_beneficiary() -> None:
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


# ---- conformance vectors ----------------------------------------------------


@pytest.mark.parametrize("vector", VECTORS["vectors"], ids=lambda vector: vector["id"])
def test_every_list_vector_meets_the_published_schema_as_expected(vector: dict[str, Any]) -> None:
    expected = vector["expected"]
    value = json.loads(vector["raw"])
    schema_valid = VALIDATOR.is_valid(value)
    if expected["outcome"] == "accept" or expected.get("stage") != "decode":
        assert schema_valid
    elif expected.get("schema_outcome") == "accept":
        assert schema_valid
    else:
        assert not schema_valid


@pytest.mark.parametrize("vector", VECTORS["vectors"], ids=lambda vector: vector["id"])
def test_the_observer_reaches_every_list_vector_verdict(vector: dict[str, Any]) -> None:
    expected = {key: value for key, value in vector["expected"].items() if key != "schema_outcome"}
    assert GENERATOR["list_verdict"](vector["raw"], _request(vector)) == expected


def test_accepted_list_vectors_are_canonical() -> None:
    for vector in VECTORS["vectors"]:
        if vector["expected"]["outcome"] == "accept":
            value = json.loads(vector["raw"])
            assert contract.canonical_json_bytes(value).decode("utf-8") == vector["raw"]


def test_every_list_refusal_names_a_defined_class_and_stage() -> None:
    classes = set()
    for vector in VECTORS["vectors"]:
        expected = vector["expected"]
        if expected["outcome"] == "reject":
            assert expected["error_class"] in VECTORS["error_classes"]
            assert expected["stage"] in VECTORS["stages"]
            classes.add(expected["error_class"])
    assert classes == set(VECTORS["error_classes"])


def test_patterns_follow_ecma_end_of_input_in_the_list_too() -> None:
    raw = next(v["raw"] for v in VECTORS["vectors"] if v["id"] == "reject-list-id-trailing-newline")
    value = json.loads(raw)
    assert Draft202012Validator(SCHEMA).is_valid(value)
    assert not VALIDATOR.is_valid(value)


# ---- builder and decode -----------------------------------------------------


def _list(**overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "scope": SCOPE,
        "list_id": UUID(int=2, version=4),
        "as_of": T0 + timedelta(hours=3),
        "coverage_from": T0,
        "observed_through": T0 + timedelta(minutes=30),
    }
    values.update(overrides)
    return payout_account_collection_list(**values)


def test_the_builder_orders_every_list() -> None:
    value = _list(
        reversal_refunds=(
            ListedReversalRefund("binance:pay:B", "binance:withdraw:x", T0),
            ListedReversalRefund("binance:deposit:A", "binance:pay:y", T0),
        ),
        payout_fundings=(
            ListedPayoutFunding("binance:sub_transfer:2", Decimal("1"), "USDT"),
            ListedPayoutFunding("binance:sub_transfer:1", Decimal("2.50"), "USDT"),
        ),
        pass_through=ListedPassThrough(
            T0, {"USDT": Decimal("1.0"), "USDC": Decimal("0")}, Decimal("100")
        ),
    )
    assert [entry["refund_cash_flow_id"] for entry in value["reversal_refunds"]] == [
        "binance:deposit:A",
        "binance:pay:B",
    ]
    assert [entry["payout_amount"] for entry in value["untagged_payout_fundings"]] == ["2.5", "1"]
    assert value["pass_through"]["amounts"] == [
        {"currency": "USDC", "amount": "0"},
        {"currency": "USDT", "amount": "1"},
    ]
    assert value["test_marker"] is True


def test_the_builder_refuses_a_reversed_payout_after_as_of() -> None:
    with pytest.raises(PayoutAccountFactContractError) as caught:
        _list(
            reversal_refunds=(
                ListedReversalRefund(
                    "binance:pay:B", "binance:withdraw:x", T0 + timedelta(hours=4)
                ),
            )
        )
    assert caught.value.error_class == "invariant_violation"


@pytest.mark.parametrize(
    "payload",
    [
        b"\xff",
        b"\xef\xbb\xbf" + GOLDEN_BYTES,
        GOLDEN_BYTES.decode("utf-8").encode("utf-16"),
    ],
    ids=["not-utf8", "bom", "utf16"],
)
def test_list_bytes_other_than_strict_utf8_are_refused(payload: bytes) -> None:
    with pytest.raises(PayoutAccountFactContractError) as caught:
        decode_payout_account_collection_list(payload)
    assert caught.value.error_class == "schema_violation"


def test_a_repeated_member_or_lone_surrogate_in_a_list_is_refused() -> None:
    text = GOLDEN_BYTES.decode("utf-8")
    repeated = text.replace('"venue":"binance"', '"venue":"binance","venue":"binance"', 1)
    surrogate = text.replace('"tenant_id":"acme"', '"tenant_id":"acme\\ud800"', 1)
    for payload in (repeated, surrogate):
        with pytest.raises(PayoutAccountFactContractError) as caught:
            decode_payout_account_collection_list(payload)
        assert caught.value.error_class == "schema_violation"
