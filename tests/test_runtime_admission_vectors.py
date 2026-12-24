"""Evaluate shared raw inputs using the actual contract decoders."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

from custos.contracts.runtime_admission_inputs import (
    InputError,
    parse_declaration,
    parse_revocation_list,
)
from custos.contracts.runtime_candidate_receipts import (
    CertificateSigner,
    KeySigner,
    acceptance_clock_issue,
    issuer_issue,
    pair_issue,
    parse_acceptance,
    parse_promotion,
)

ROOT = Path(__file__).resolve().parents[1]
PATH = ROOT / "docs/authority/runtime-admission-vectors-v1.json"
SUITE = json.loads(PATH.read_bytes())


@pytest.mark.parametrize("name", ["inputs", "vectors"])
def test_published_files_are_what_the_code_generates(name):
    script = ROOT / f"scripts/generate_runtime_admission_{name}.py"
    done = subprocess.run(
        [sys.executable, "-B", str(script), "--check"], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr


def test_registry_and_code_sets():
    index = json.loads((ROOT / "docs/authority/contract-revisions-v1.json").read_bytes())
    row = index["contracts"][SUITE["contract_id"]]
    assert row["revision"] == SUITE["contract_revision"]
    assert ROOT / row["vectors_path"] == PATH
    reasons = SUITE["startup_reasons"]
    assert {k: len(v) for k, v in reasons.items()} == {
        "absent": 1,
        "incomplete": 7,
        "invalid": 35,
        "aged": 4,
        "revoked": 5,
    }
    codes = [code for group in reasons.values() for code in group]
    gate = SUITE["live_gate_codes"]
    assert len(set(codes)) == len(codes) == 52
    assert len(set(gate)) == len(gate) == 16
    assert set(gate) - set(codes) == {"admission_not_accepted", "revocation_verifier_error"}
    assert not set(gate) & {"receipt_a_expired", "receipt_b_expired"}
    assert all(re.fullmatch("[a-z][a-z0-9_]{0,63}", code) for code in [*codes, *gate])
    priorities = SUITE["revocation_order"]
    assert priorities == [
        "candidate_digest",
        "source_revision",
        "receipt_b",
        "receipt_a",
        "promotion_receipt",
    ]
    assert set(reasons["revoked"]) == {"revoked_" + k for k in priorities}


def test_required_boundaries_and_raw_duplicates():
    rows = {v["name"]: v for v in SUITE["vectors"]}
    assert len(rows) == len(SUITE["vectors"])
    assert {
        "window_72h",
        "window_over",
        "expiry_equal",
        "expiry_before",
        "issued_300",
        "issued_301",
        "rollback",
        "equal_sequence",
        "revoked_all",
        "fixture_mismatch",
        "publication_mismatch",
        "digest_uppercase",
        "digest_prefix",
        "sequence_float",
        "declaration_valid",
        "declaration_duplicate",
        "declaration_extra",
        "list_extra",
        "entry_duplicate",
        "list_duplicate",
        "list_empty",
    } <= rows.keys()
    for kind in SUITE["revocation_order"]:
        assert rows["match_" + kind]["expected"]["reason_code"] == "revoked_" + kind
    for name in ("entry_duplicate", "list_duplicate", "declaration_duplicate"):
        assert rows[name]["expected"]["reason_code"] == "document_duplicate_key"
    assert rows["window_72h"]["expected"]["outcome"] == "valid_input"
    assert rows["window_over"]["expected"]["reason_code"] == "revocation_window_invalid"
    assert rows["expiry_equal"]["expected"]["reason_code"] == "revocation_list_expired"
    assert rows["revoked_all"]["expected"]["reason_code"] == "revoked_candidate_digest"


def proven(row):
    fields = dict(row["signer"])
    return {"certificate": CertificateSigner, "key": KeySigner}[fields.pop("kind")](**fields)


def evaluate_receipts(row):
    now = datetime.fromisoformat(row["now"])
    if row["kind"] == "acceptance_pair":
        return pair_issue(
            parse_acceptance(row["receipt_a_utf8"].encode(), "receipt_a"),
            parse_acceptance(row["receipt_b_utf8"].encode(), "receipt_b"),
        )
    raw = row["document_utf8"].encode()
    if row["kind"] == "candidate_acceptance":
        slot = row["slot"]
        receipt = parse_acceptance(raw, slot)
        return issuer_issue(
            receipt.value["issuer"], proven(row), slot + "_identity_mismatch"
        ) or acceptance_clock_issue(receipt, now)
    promotion = parse_promotion(raw)
    return issuer_issue(
        promotion.value["issuer"], proven(row), "promotion_identity_mismatch"
    ) or promotion.clock_issue(now)


def evaluate(row):
    try:
        if row["kind"] in ("candidate_acceptance", "acceptance_pair", "promotion_receipt"):
            return evaluate_receipts(row)
        raw = row["document_utf8"].encode()
        if row["kind"] == "candidate_declaration":
            parse_declaration(raw)
            return None
        assert row["kind"] == "revocation_list"
        document = parse_revocation_list(raw)
        issue = document.current_issue(
            now=datetime.fromisoformat(row["now"]), high_water=row["high_water"]
        )
        if issue and issue != "revocation_list_expired":
            return issue
        return document.match(**row["bindings"]) or issue
    except InputError as error:
        return error.code


@pytest.mark.parametrize("row", SUITE["vectors"], ids=lambda v: v["name"])
def test_shared_input(row):
    expected = row["expected"]
    code = evaluate(row)
    assert code == expected["reason_code"]
    if code is None:
        assert expected == {"outcome": "valid_input", "reason_class": None, "reason_code": None}
    else:
        assert expected["outcome"] == "refused"
        assert code in SUITE["startup_reasons"][expected["reason_class"]]


def alter(raw, change):
    """Apply one published change to the text of a case."""
    document = json.loads(raw)
    *parents, last = change["member"].split("/")[1:]
    target = document
    for part in parents:
        target = target[int(part) if isinstance(target, list) else part]
    if isinstance(target, list):
        last = int(last)
    if change.get("remove"):
        del target[last]
    else:
        target[last] = change["set"]
    return json.dumps(document)


CASES = {row["name"]: row for row in SUITE["vectors"]}


@pytest.mark.parametrize("case", sorted({row["case"] for row in SUITE["altered"]["changes"]}))
def test_every_altered_member_is_refused(case):
    row = CASES[case]
    changes = [change for change in SUITE["altered"]["changes"] if change["case"] == case]
    accepted = [
        change
        for change in changes
        if evaluate(dict(row, document_utf8=alter(row["document_utf8"], change)))
        != "document_shape_differs"
    ]
    assert not accepted
