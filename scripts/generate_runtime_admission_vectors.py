#!/usr/bin/env python3
"""Build language-neutral wire cases. Preserve duplicate keys in each raw document."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "docs/authority/runtime-admission-vectors-v1.json"
REASONS = {
    "absent": ["inputs_absent"],
    "incomplete": [
        "input_missing_promotion_receipt",
        "input_missing_promotion_bundle",
        "input_missing_sigstore_trusted_root",
        "input_missing_image_digest",
        "input_missing_source_revision",
        "input_missing_revocation_list",
        "input_missing_revocation_bundle",
    ],
    "invalid": [
        "trusted_root_unreadable",
        "trusted_root_malformed",
        "trusted_root_duplicate_key",
        "image_digest_malformed",
        "source_revision_malformed",
        "running_revision_unavailable",
        "running_revision_mismatch",
        "promotion_signature_invalid",
        "promotion_identity_mismatch",
        "receipt_a_signature_invalid",
        "receipt_b_signature_invalid",
        "receipt_a_identity_mismatch",
        "receipt_b_identity_mismatch",
        "acceptance_identities_not_distinct",
        "document_duplicate_key",
        "document_shape_differs",
        "candidate_binding_mismatch",
        "target_runtime_mismatch",
        "engine_version_mismatch",
        "platform_not_admitted",
        "acceptance_run_mismatch",
        "fixture_set_mismatch",
        "receipt_validity_window_invalid",
        "pairing_window_exceeded",
        "timestamp_in_future",
        "approval_invalid",
        "revocation_signature_invalid",
        "revocation_identity_mismatch",
        "revocation_window_invalid",
        "revocation_sequence_rollback",
        "revocation_state_unreadable",
        "production_state_root_required",
        "runtime_identity_not_admitted",
        "admission_internal_error",
    ],
    "aged": [
        "promotion_receipt_expired",
        "receipt_a_expired",
        "receipt_b_expired",
        "revocation_list_expired",
    ],
    "revoked": [
        "revoked_candidate_digest",
        "revoked_source_revision",
        "revoked_receipt_a",
        "revoked_receipt_b",
        "revoked_promotion_receipt",
    ],
}
GATE_CODES = [
    "admission_not_accepted",
    "promotion_receipt_expired",
    "revocation_list_expired",
    "revoked_candidate_digest",
    "revoked_source_revision",
    "revoked_receipt_a",
    "revoked_receipt_b",
    "revoked_promotion_receipt",
    "revocation_signature_invalid",
    "revocation_identity_mismatch",
    "revocation_window_invalid",
    "revocation_sequence_rollback",
    "revocation_state_unreadable",
    "input_missing_revocation_list",
    "input_missing_revocation_bundle",
    "revocation_verifier_error",
]
SUBJECT = {
    "candidate_digest": "sha256:" + "a" * 64,
    "source_revision": "b" * 40,
    "receipt_b": "c" * 64,
    "receipt_a": "d" * 64,
    "promotion_receipt": "e" * 64,
}
NOW = "2026-10-01T00:00:00Z"
INVALID = "document_shape_differs"
DUPLICATE = "document_duplicate_key"


def compact(doc: dict) -> str:
    return json.dumps(doc, separators=(",", ":"), sort_keys=True)


def expected(code: str | None) -> dict:
    if code is None:
        return {"outcome": "valid_input", "reason_class": None, "reason_code": None}
    (group,) = [k for k, codes in REASONS.items() if code in codes]
    return {"outcome": "refused", "reason_class": group, "reason_code": code}


def declarations() -> list[dict]:
    sha = "f" * 64
    digest = "sha256:" + "1" * 64
    doc = {
        "candidate": {
            "repository": "ghcr.io/the-alephain-guild/custos",
            "digest": SUBJECT["candidate_digest"],
            "source_revision": SUBJECT["source_revision"],
            "publication_receipt_sha256": sha,
            "platforms": ["linux/amd64", "linux/arm64"],
        },
        "publication_receipt": {"path": "docs/authority/publication.json", "sha256": sha},
        "acceptance_run_id": "10000000-0000-4000-8000-000000000001",
        "fixture_set": {"reference": "ghcr.io/example/fixtures@" + digest, "digest": digest},
        "target_runtime": {
            "trading_modes": ["sandbox", "testnet", "live"],
            "engine": "nautilus",
            "engine_version": "2.0.0rc5+sodex.3",
            "platforms": ["linux/amd64"],
            "capability_contract_digest": "2" * 64,
            "safety_policy_schema": "RunnerAggregateCapPolicyV1",
            "environment_id": "example",
        },
    }
    cases = []

    def add(name, raw, code=INVALID):
        cases.append(
            {
                "name": name,
                "kind": "candidate_declaration",
                "now": NOW,
                "document_utf8": raw,
                "expected": expected(code),
            }
        )

    good = compact(doc)
    add("declaration_valid", good, None)
    add("declaration_extra", compact(dict(doc, accepted=True)))
    add(
        "declaration_duplicate",
        good.replace(
            '"candidate":{', '"candidate":{"digest":"' + SUBJECT["candidate_digest"] + '",'
        ),
        DUPLICATE,
    )
    add("declaration_missing", compact({k: v for k, v in doc.items() if k != "fixture_set"}))
    add("digest_uppercase", good.replace("a" * 64, "A" * 64))
    add("digest_prefix", good.replace(SUBJECT["candidate_digest"], "a" * 64))
    add("revision_length", good.replace("b" * 40, "b" * 39))
    add("fixture_tag", good.replace("@" + digest, ":latest"))
    add(
        "fixture_mismatch",
        good.replace("@" + digest, "@sha256:" + "9" * 64),
        "fixture_set_mismatch",
    )
    add("publication_mismatch", good.replace(sha, "9" * 64, 1), "candidate_binding_mismatch")
    add("platform_duplicate", good.replace('["linux/amd64"]', '["linux/amd64","linux/amd64"]'))
    add("run_id_uppercase", good.replace("10000000-", "A0000000-"))
    return cases


def revocations() -> list[dict]:
    empty = {
        "schema_version": 1,
        "entries_commit": "3" * 40,
        "entries_author": "example",
        "triggering_actor": "operator",
        "sequence": 17,
        "issued_at": NOW,
        "expires_at": "2026-10-04T00:00:00Z",
        "entries": [],
    }
    cases = []

    def add(name, code=None, *, now=NOW, high_water=16, raw=None, **changes):
        cases.append(
            {
                "name": name,
                "kind": "revocation_list",
                "now": now,
                "high_water": high_water,
                "bindings": SUBJECT,
                "document_utf8": raw if raw is not None else compact(dict(empty, **changes)),
                "expected": expected(code),
            }
        )

    good = compact(empty)
    add("list_empty", high_water=0)
    add("window_72h")
    add("window_over", "revocation_window_invalid", expires_at="2026-10-04T00:00:01Z")
    add("window_empty", "revocation_window_invalid", expires_at=NOW)
    add("expiry_equal", "revocation_list_expired", now=empty["expires_at"])
    add("expiry_before", now="2026-10-03T23:59:59Z")
    add("issued_300", now="2026-09-30T23:55:00Z")
    add("issued_301", "timestamp_in_future", now="2026-09-30T23:54:59Z")
    add("rollback", "revocation_sequence_rollback", high_water=18)
    add("equal_sequence", high_water=17)
    add("list_extra", INVALID, accepted=True)
    add(
        "list_missing",
        INVALID,
        raw=compact({k: v for k, v in empty.items() if k != "entries_commit"}),
    )
    add(
        "list_duplicate",
        DUPLICATE,
        raw=good.replace('"sequence":17', '"sequence":17,"sequence":17'),
    )
    for kind, value in (
        ("float", 17.0),
        ("boolean", True),
        ("string", "17"),
        ("negative", -1),
        ("zero", 0),
    ):
        add("sequence_" + kind, INVALID, sequence=value)
    add("unknown_kind", INVALID, entries=[{"kind": "all", "value": "a" * 64}])
    add(
        "wrong_digest_kind",
        INVALID,
        entries=[{"kind": "receipt_b", "value": SUBJECT["candidate_digest"]}],
    )
    rows = [{"kind": k, "value": v} for k, v in SUBJECT.items()]
    add(
        "entry_duplicate",
        DUPLICATE,
        raw=compact(dict(empty, entries=rows[:1])).replace(
            '"kind":', '"kind":"candidate_digest","kind":'
        ),
    )
    add("entry_repeated", INVALID, entries=[rows[0], rows[0]])
    for row in rows:
        add("match_" + row["kind"], "revoked_" + row["kind"], entries=[row])
    add("revoked_all", "revoked_candidate_digest", entries=rows[::-1])
    add("receipts_only", "revoked_receipt_b", entries=rows[2:][::-1])
    add("other_release", entries=[{"kind": "source_revision", "value": "1" * 40}])
    add("same_hash_other_role", entries=[{"kind": "receipt_a", "value": SUBJECT["receipt_b"]}])
    return cases


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    suite = {
        "schema_version": 1,
        "contract_id": "alephain.custos.runtime_admission.v1",
        "contract_revision": 1,
        "scope": "Input parsing, binding and revocation decisions only. No signature or runtime verdict.",
        "startup_reasons": REASONS,
        "live_gate_codes": GATE_CODES,
        "revocation_order": list(SUBJECT),
        "vectors": declarations() + revocations(),
    }
    payload = (json.dumps(suite, ensure_ascii=False, indent=2) + "\n").encode()
    sidecar = OUTPUT.with_suffix(".json.sha256")
    checksum = (hashlib.sha256(payload).hexdigest() + "  " + OUTPUT.name + "\n").encode()
    for path, content in ((OUTPUT, payload), (sidecar, checksum)):
        if args.check:
            if not path.is_file() or path.read_bytes() != content:
                raise SystemExit(f"regenerate the admission vectors: {path.name}")
        else:
            path.write_bytes(content)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
