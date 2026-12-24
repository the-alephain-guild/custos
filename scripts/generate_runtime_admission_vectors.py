#!/usr/bin/env python3
"""Build language-neutral wire cases. Preserve duplicate keys in each raw document."""

from __future__ import annotations

import argparse
import base64
import copy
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
        "issuer_profile_not_trusted",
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
ZERO_ID = "00000000-0000-0000-0000-000000000000"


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
    add("run_id_zero", good.replace(doc["acceptance_run_id"], ZERO_ID))
    add("declaration_without_live", good.replace('["sandbox","testnet","live"]', '["sandbox"]'))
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
    add("high_water_negative", "revocation_state_unreadable", high_water=-1)
    add("issued_no_such_day", INVALID, issued_at="2026-09-31T00:00:00Z")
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


CANDIDATE = {
    "repository": "ghcr.io/the-alephain-guild/custos",
    "digest": SUBJECT["candidate_digest"],
    "source_revision": SUBJECT["source_revision"],
    "publication_receipt_sha256": "f" * 64,
    "platforms": ["linux/amd64", "linux/arm64"],
}
OIDC = "https://token.actions.githubusercontent.com"
ROLES = {
    "crucible_acceptance": (
        "tesseract-trading-ltd/crucible-rust",
        "accept-custos-runtime-candidate.yml",
        "v1-team-runtime-candidate-acceptance",
    ),
    "custos_acceptance": (
        "the-alephain-guild/custos",
        "accept-runtime-candidate.yml",
        "v1-team-runtime-self-acceptance",
    ),
    "custos_promotion": (
        "the-alephain-guild/custos",
        "promote-runtime-candidate.yml",
        "v1-team-runtime-promotion",
    ),
}


def github_issuer(role: str) -> dict:
    repository, workflow, environment = ROLES[role]
    path = ".github/workflows/" + workflow
    return {
        "profile": "github_oidc",
        "role": role,
        "repository": repository,
        "revision": "4" * 40,
        "source_ref": "refs/heads/main",
        "run_id": "51460886503",
        "run_attempt": 1,
        "runner_environment": "github_hosted",
        "oidc_issuer": OIDC,
        "workflow_file": path,
        "workflow_identity": f"https://github.com/{repository}/{path}@refs/heads/main",
        "trigger": "workflow_dispatch",
        "environment": environment,
    }


def team_issuer(role: str) -> dict:
    return {
        "profile": "team_kms",
        "role": role,
        "repository": ROLES[role][0],
        "revision": "4" * 40,
        "source_ref": "refs/heads/main",
        "run_id": "20000000-0000-4000-8000-000000000002",
        "run_attempt": 1,
        "runner_environment": "team_ephemeral",
        # Only receipt A has a team signer, so the other roles borrow its identity.
        "signing_identity": "urn:alephain:receipt-issuer:crucible-acceptance-v1",
        "signing_key_id": "example-5",
        "signing_public_key_sha256": "5" * 64,
        "signature_algorithm": "ecdsa_p256_sha256",
        "builder_image_digest": "sha256:" + "6" * 64,
    }


def certificate(stated: dict, **changes: str) -> dict:
    """The signer that a correct signature by this issuer proves."""
    return {
        "kind": "certificate",
        "issuer": stated["oidc_issuer"],
        "identity": stated["workflow_identity"],
        "repository": stated["repository"],
        "revision": stated["revision"],
        "source_ref": stated["source_ref"],
        "trigger": stated["trigger"],
        "runner_environment": "github-hosted",
        **changes,
    }


def public_key(issuer: dict) -> dict:
    return {
        "kind": "key",
        "key_id": issuer["signing_key_id"],
        "public_key_sha256": issuer["signing_public_key_sha256"],
    }


def approval(mechanism: str) -> dict:
    return {
        "mode": "self",
        "mechanism": mechanism,
        "policy_sha256": "7" * 64,
        "triggering_actor": "operator",
        "approvers": ["operator"],
        "same_person": True,
        "approved_at": "2026-09-29T00:00:00Z",
    }


def acceptance(role: str, accepted: str, expires: str) -> dict:
    return {
        "schema_version": 2,
        "status": "ACCEPTED",
        "issuer": github_issuer(role),
        "evidence": {
            "commands": [
                {
                    "command": "observe round trip",
                    "exit_code": 0,
                    "started_at": "2026-09-28T23:00:00Z",
                    "finished_at": "2026-09-28T23:10:00Z",
                    "output_sha256": "8" * 64,
                }
            ],
            "receipts": [
                {"path": "evidence/output.json", "sha256": "8" * 64, "size_bytes": 10},
            ],
        },
        "accepted_at": accepted,
        "expires_at": expires,
        "candidate": copy.deepcopy(CANDIDATE),
        "observed": {
            "index_digest": CANDIDATE["digest"],
            "platforms": [
                {
                    "platform": "linux/amd64",
                    "manifest_digest": "sha256:" + "9" * 64,
                    "config_digest": "sha256:" + "0" * 64,
                    "layers": ["sha256:" + "1" * 64, "sha256:" + "2" * 64],
                    "revision_label": CANDIDATE["source_revision"],
                    "source_revision_file": CANDIDATE["source_revision"],
                }
            ],
        },
        "target_runtime": {
            "trading_modes": ["sandbox", "testnet", "live"],
            "engine": "nautilus",
            "engine_version": "2.0.0rc5+sodex.3",
            "platforms": ["linux/amd64"],
            "capability_contract_digest": "2" * 64,
            "safety_policy_schema": "RunnerAggregateCapPolicyV1",
            "environment_id": "example",
        },
        "acceptance_run_id": "10000000-0000-4000-8000-000000000001",
        "fixture_set_digest": "sha256:" + "1" * 64,
        "invariants": {
            "exact_digest_reverified": True,
            "layers_rehashed": True,
            "rebuild_permitted": False,
            "retag_substitute_permitted": False,
        },
    }


def tested() -> dict:
    return {
        **acceptance("custos_acceptance", "2026-09-29T00:00:00Z", "2026-10-29T00:00:00Z"),
        "receipt_id": "CUSTOS-RUNTIME-CANDIDATE-SELF-ACCEPTANCE-V2",
        "owner": "custos",
        "acceptance_scope": "runtime-self-acceptance",
        "approval": approval("environment_review"),
        "deferred_to_gate": ["block storage snapshot"],
    }


def reference(raw: str) -> dict:
    data = raw.encode()
    return {"sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data)}


def deployed(other: str) -> dict:
    return {
        **acceptance("crucible_acceptance", "2026-09-30T00:00:00Z", "2026-10-30T00:00:00Z"),
        "receipt_id": "CRUCIBLE-RUNTIME-CANDIDATE-DEPLOYED-ACCEPTANCE-V2",
        "owner": "crucible",
        "acceptance_scope": "deployed-runtime-round-trip",
        "approval": approval("pull_request_review"),
        "deployment": {
            "server_image_digest": "sha256:" + "3" * 64,
            "runner_capability_manifest_sha256": "4" * 64,
            "cap_policy_sha256": "5" * 64,
            "migration_heads": {"control": 58, "live": 202, "sim": 202},
            "live_and_sim_databases_are_separate": True,
        },
        "references": {"custos_runtime_acceptance": reference(other)},
    }


def changed(doc: dict, path: str, value) -> dict:
    """A copy with one member set, or dropped when the value is None."""
    result = copy.deepcopy(doc)
    *parents, last = [int(part) if part.isdigit() else part for part in path.split(".")]
    target = result
    for part in parents:
        target = target[part]
    if value is None:
        del target[last]
    else:
        target[last] = value
    return result


def acceptances() -> list[dict]:
    b = tested()
    a = deployed(compact(b))
    cases = []

    def add(name, doc, code=None, *, slot="receipt_a", signer=None, now=NOW, raw=None):
        proven = signer or (
            certificate(doc["issuer"]) if doc["issuer"]["profile"] == "github_oidc" else None
        )
        cases.append(
            {
                "name": name,
                "kind": "candidate_acceptance",
                "slot": slot,
                "now": now,
                "signer": proven or public_key(doc["issuer"]),
                "document_utf8": raw if raw is not None else compact(doc),
                "expected": expected(code),
            }
        )

    mismatch = "receipt_a_identity_mismatch"
    add("receipt_a_valid", a)
    add("receipt_b_valid", b, slot="receipt_b")
    add("receipt_b_as_a", b, "acceptance_identities_not_distinct")
    add("receipt_a_as_b", a, "acceptance_identities_not_distinct", slot="receipt_b")
    good = compact(a)
    add(
        "receipt_duplicate",
        a,
        DUPLICATE,
        raw=good.replace('"status":', '"status":"ACCEPTED","status":'),
    )
    add(
        "receipt_nested_duplicate",
        a,
        DUPLICATE,
        raw=good.replace('"exit_code":0', '"exit_code":1,"exit_code":0'),
    )
    add("receipt_extra", dict(a, result="passed"), INVALID)
    add("receipt_v1", changed(a, "schema_version", 1), INVALID)
    for path in ("expires_at", "approval", "deployment", "observed", "issuer.environment"):
        add("receipt_without_" + path.replace(".", "_"), changed(a, path, None), INVALID)
    add(
        "receipt_b_without_deferred",
        changed(b, "deferred_to_gate", None),
        INVALID,
        slot="receipt_b",
    )

    # Issuers. A signer is what the signature proved; the document only states one.
    team = dict(a, issuer=team_issuer("crucible_acceptance"))
    add("issuer_team_signed", team, "issuer_profile_not_trusted")
    add(
        "issuer_team_b",
        dict(b, issuer=team_issuer("custos_acceptance")),
        INVALID,
        slot="receipt_b",
    )
    add(
        "issuer_team_self_hosted",
        changed(team, "issuer.runner_environment", "team_self_hosted"),
        INVALID,
    )
    add(
        "issuer_team_self_hosted_b",
        dict(
            b, issuer=dict(team_issuer("custos_acceptance"), runner_environment="team_self_hosted")
        ),
        INVALID,
        slot="receipt_b",
    )
    add(
        "issuer_mixed_team",
        changed(team, "issuer.oidc_issuer", OIDC),
        INVALID,
    )
    add("issuer_mixed_github", changed(a, "issuer.signing_key_id", "example-5"), INVALID)
    add(
        "issuer_relabelled",
        changed(team, "issuer.profile", "github_oidc"),
        INVALID,
        signer=public_key(team["issuer"]),
    )
    add("issuer_other_role", changed(a, "issuer.role", "custos_acceptance"), INVALID)
    add("issuer_promotion_role", dict(a, issuer=github_issuer("custos_promotion")), INVALID)
    add("issuer_tag", changed(a, "issuer.source_ref", "refs/tags/v1.0.0"), INVALID)
    add("issuer_scheduled", changed(a, "issuer.trigger", "schedule"), INVALID)
    add("issuer_run_id_number", changed(a, "issuer.run_id", 51460886503), INVALID)
    self_hosted = changed(a, "issuer.runner_environment", "team_self_hosted")
    add(
        "runner_self_hosted_a",
        self_hosted,
        signer=certificate(a["issuer"], runner_environment="self-hosted"),
    )
    add(
        "runner_self_hosted_b",
        changed(b, "issuer.runner_environment", "team_self_hosted"),
        INVALID,
        slot="receipt_b",
    )
    add("runner_ephemeral", changed(a, "issuer.runner_environment", "team_ephemeral"), INVALID)
    add("runner_not_certified", self_hosted, mismatch)
    add(
        "runner_misstated",
        a,
        mismatch,
        signer=certificate(a["issuer"], runner_environment="self-hosted"),
    )
    for field, value in (
        ("issuer", "https://issuer.example.invalid"),
        ("identity", github_issuer("custos_promotion")["workflow_identity"]),
        ("repository", "example/fork"),
        ("revision", "0" * 40),
        ("source_ref", "refs/heads/feature"),
        ("trigger", "push"),
    ):
        add("signer_" + field, a, mismatch, signer=certificate(a["issuer"], **{field: value}))
    add("signer_key", a, mismatch, signer=public_key(team["issuer"]))
    for name, signer in (
        ("identity", certificate(github_issuer("custos_promotion"))),
        ("runner", certificate(b["issuer"], runner_environment="self-hosted")),
    ):
        add("signer_b_" + name, b, "receipt_b_identity_mismatch", slot="receipt_b", signer=signer)

    # Bindings inside one document.
    binding = "candidate_binding_mismatch"
    add("observed_index", changed(a, "observed.index_digest", "sha256:" + "b" * 64), binding)
    for name in ("revision_label", "source_revision_file"):
        add(
            "observed_" + name,
            changed(a, f"observed.platforms.0.{name}", "c" * 40),
            binding,
        )
    add(
        "observed_platform_missing",
        changed(a, "target_runtime.platforms", ["linux/amd64", "linux/arm64"]),
        "target_runtime_mismatch",
    )
    add("command_failed", changed(a, "evidence.commands.0.exit_code", 1), INVALID)
    add(
        "command_ends_before_start",
        changed(a, "evidence.commands.0.finished_at", "2026-09-28T22:59:59Z"),
        INVALID,
    )
    add("accepted_no_such_day", changed(a, "accepted_at", "2026-09-31T00:00:00Z"), INVALID)
    add(
        "approved_no_such_day",
        changed(a, "approval.approved_at", "2026-09-31T00:00:00Z"),
        INVALID,
    )
    twice = [
        a["observed"]["platforms"][0],
        dict(a["observed"]["platforms"][0], manifest_digest="sha256:" + "8" * 64),
    ]
    add("observed_platform_twice", changed(a, "observed.platforms", twice), binding)
    add("receipt_without_live", changed(a, "target_runtime.trading_modes", ["sandbox"]), INVALID)
    add(
        "receipt_b_without_live",
        changed(b, "target_runtime.trading_modes", ["sandbox"]),
        INVALID,
        slot="receipt_b",
    )
    add("command_output_lost", changed(a, "evidence.commands.0.output_sha256", "a" * 64), INVALID)

    # Approvals.
    bad = "approval_invalid"
    separate = changed(
        dict(a, approval=dict(a["approval"], mode="separate", approvers=["reviewer"])),
        "approval.same_person",
        False,
    )
    add("approval_separate", separate)
    add("approval_separate_same", changed(separate, "approval.same_person", True), bad)
    add(
        "approval_separate_own",
        changed(separate, "approval.approvers", ["reviewer", "operator"]),
        bad,
    )
    add("approval_separate_alone", changed(a, "approval.mode", "separate"), bad)
    add("approval_separate_nobody", changed(separate, "approval.approvers", []), bad)
    add("approval_own_hidden", changed(a, "approval.same_person", False), bad)
    add("approval_own_misstated", changed(a, "approval.approvers", ["reviewer"]), bad)
    add(
        "approval_by_another",
        changed(changed(a, "approval.approvers", ["reviewer"]), "approval.same_person", False),
    )
    add("approval_merged_alone", changed(a, "approval.approvers", []))
    add("approval_b_nobody", changed(b, "approval.approvers", []), bad, slot="receipt_b")
    add("approval_unread", changed(a, "approval.mechanism", "direct_push"), INVALID)

    # Clocks.
    window = "receipt_validity_window_invalid"
    add("validity_over", changed(a, "expires_at", "2026-10-30T00:00:01Z"), window)
    add("validity_under", changed(a, "expires_at", "2026-10-29T23:59:59Z"), window)
    add("receipt_a_last_second", a, now="2026-10-29T23:59:59Z")
    add("receipt_a_expiry", a, "receipt_a_expired", now="2026-10-30T00:00:00Z")
    add("receipt_b_expiry", b, "receipt_b_expired", slot="receipt_b", now="2026-10-29T00:00:00Z")
    add("receipt_ahead_300", a, now="2026-09-29T23:55:00Z")
    add("receipt_ahead_301", a, "timestamp_in_future", now="2026-09-29T23:54:59Z")
    for name, minute, code in (("300", "05:00", None), ("301", "05:01", "timestamp_in_future")):
        later = changed(a, "approval.approved_at", f"2026-10-01T00:{minute}Z")
        add("approval_ahead_" + name, later, code)
    return cases


def pairs() -> list[dict]:
    b = tested()
    cases = []

    def add(name, code=None, *, a_changes=(), b_changes=(), refer=True):
        other = b
        for path, value in b_changes:
            other = changed(other, path, value)
        doc = deployed(compact(other) if refer else compact(b) + " ")
        for path, value in a_changes:
            doc = changed(doc, path, value)
        cases.append(
            {
                "name": name,
                "kind": "acceptance_pair",
                "now": NOW,
                "receipt_a_utf8": compact(doc),
                "receipt_b_utf8": compact(other),
                "expected": expected(code),
            }
        )

    add("pair_valid")
    digest, revision = "sha256:" + "b" * 64, "c" * 40
    observed = "observed.platforms.0."
    binding = "candidate_binding_mismatch"
    add(
        "pair_digest",
        binding,
        b_changes=[("candidate.digest", digest), ("observed.index_digest", digest)],
    )
    add(
        "pair_revision",
        binding,
        b_changes=[
            ("candidate.source_revision", revision),
            (observed + "revision_label", revision),
            (observed + "source_revision_file", revision),
        ],
    )
    add("pair_publication", binding, b_changes=[("candidate.publication_receipt_sha256", "1" * 64)])
    add(
        "pair_run",
        "acceptance_run_mismatch",
        b_changes=[("acceptance_run_id", "10000000-0000-4000-8000-000000000002")],
    )
    add("pair_no_such_day", INVALID, b_changes=[("approval.approved_at", "2026-09-31T00:00:00Z")])
    add("pair_other_b", "acceptance_run_mismatch", refer=False)
    add("pair_fixtures", "fixture_set_mismatch", b_changes=[("fixture_set_digest", digest)])
    arm = dict(b["observed"]["platforms"][0], platform="linux/arm64")
    for name, change in (
        ("modes", [("target_runtime.trading_modes", ["live"])]),
        ("engine_version", [("target_runtime.engine_version", "2.0.0")]),
        (
            "platforms",
            [
                ("target_runtime.platforms", ["linux/arm64"]),
                ("observed.platforms", [b["observed"]["platforms"][0], arm]),
            ],
        ),
        ("capability", [("target_runtime.capability_contract_digest", "3" * 64)]),
        ("environment", [("target_runtime.environment_id", "other")]),
    ):
        add("pair_" + name, "target_runtime_mismatch", b_changes=change)
    for name, day, code in (
        ("pair_seven_days", "00:00:00", None),
        ("pair_over_seven_days", "00:00:01", "pairing_window_exceeded"),
    ):
        add(
            name,
            code,
            a_changes=[
                ("accepted_at", f"2026-10-06T{day}Z"),
                ("expires_at", f"2026-11-05T{day}Z"),
            ],
        )
    for name, second, code in (
        ("pair_b_later", "00", None),
        ("pair_b_later_over", "01", "pairing_window_exceeded"),
    ):
        add(
            name,
            code,
            b_changes=[
                ("accepted_at", f"2026-10-07T00:00:{second}Z"),
                ("expires_at", f"2026-11-06T00:00:{second}Z"),
            ],
        )
    return cases


def promotions() -> list[dict]:
    b = compact(tested())
    a = compact(deployed(b))

    def embed(raw: str) -> dict:
        return {
            **reference(raw),
            "receipt_base64": base64.b64encode(raw.encode()).decode(),
            "sigstore_bundle_base64": base64.b64encode(b"example bundle, not verified").decode(),
        }

    doc = {
        "schema_version": 2,
        "receipt_id": "CUSTOS-RUNTIME-CANDIDATE-PROMOTION-V2",
        "status": "PROMOTED_UNCHANGED",
        "issuer": github_issuer("custos_promotion"),
        "approval": approval("environment_review"),
        "candidate": copy.deepcopy(CANDIDATE),
        "inputs": {
            "publication": {
                "receipt_id": "EXAMPLE-PUBLICATION",
                "sha256": CANDIDATE["publication_receipt_sha256"],
                "size_bytes": 10,
            },
            "crucible_acceptance": embed(a),
            "custos_runtime_acceptance": embed(b),
        },
        "invariants": {
            "manifest_digest_before": CANDIDATE["digest"],
            "manifest_digest_after": CANDIDATE["digest"],
            "exact_digest_unchanged": True,
            "image_rebuilt": False,
            "tag_repointed": False,
            "registry_mutated": False,
        },
        "promoted_at": "2026-09-30T12:00:00Z",
        "expires_at": "2026-10-29T00:00:00Z",
        "artifact_runtime_ready": True,
        "system_production_ready": False,
    }
    cases = []

    def add(name, code=None, *, value=doc, now=NOW, raw=None, signer=None):
        proven = signer or (
            certificate(value["issuer"])
            if value["issuer"]["profile"] == "github_oidc"
            else public_key(value["issuer"])
        )
        cases.append(
            {
                "name": name,
                "kind": "promotion_receipt",
                "now": now,
                "signer": proven,
                "document_utf8": raw if raw is not None else compact(value),
                "expected": expected(code),
            }
        )

    add("promotion_valid")
    good = compact(doc)
    add(
        "promotion_duplicate",
        DUPLICATE,
        raw=good.replace('"status":', '"status":"PROMOTED_UNCHANGED","status":'),
    )
    add("promotion_extra", INVALID, value=dict(doc, workflow={}))
    add("promotion_missing", INVALID, value=changed(doc, "expires_at", None))
    team = team_issuer("custos_promotion")
    add("promotion_team_signed", INVALID, value=dict(doc, issuer=team))
    add(
        "promotion_team_self_hosted",
        INVALID,
        value=dict(doc, issuer=dict(team, runner_environment="team_self_hosted")),
    )
    add(
        "promotion_signer",
        "promotion_identity_mismatch",
        signer=certificate(github_issuer("custos_acceptance")),
    )
    mismatch = "promotion_identity_mismatch"
    self_hosted = certificate(doc["issuer"], runner_environment="self-hosted")
    add("promotion_self_hosted_certificate", mismatch, signer=self_hosted)
    add(
        "promotion_self_hosted",
        INVALID,
        value=changed(doc, "issuer.runner_environment", "team_self_hosted"),
        signer=self_hosted,
    )
    add("promotion_signer_key", mismatch, signer=public_key(team))
    for slot, key in (("a", "crucible_acceptance"), ("b", "custos_runtime_acceptance")):
        size = doc["inputs"][key]["size_bytes"] + 1
        add(
            f"promotion_receipt_{slot}_size",
            f"receipt_{slot}_signature_invalid",
            value=changed(doc, f"inputs.{key}.size_bytes", size),
        )
        raw = a if slot == "a" else b
        flipped = raw.replace('"exit_code":0', '"exit_code":1')
        row = dict(doc["inputs"][key], receipt_base64=base64.b64encode(flipped.encode()).decode())
        add(
            f"promotion_receipt_{slot}_altered",
            f"receipt_{slot}_signature_invalid",
            value=changed(doc, "inputs." + key, row),
        )
    swapped = {
        **doc["inputs"],
        "crucible_acceptance": embed(b),
        "custos_runtime_acceptance": embed(a),
    }
    add(
        "promotion_swapped",
        "acceptance_identities_not_distinct",
        value=dict(doc, inputs=swapped),
    )
    add(
        "promotion_repeats_b",
        "acceptance_identities_not_distinct",
        value=changed(doc, "inputs.crucible_acceptance", embed(b)),
    )
    add(
        "promotion_base64",
        INVALID,
        value=changed(doc, "inputs.crucible_acceptance.receipt_base64", "abcde"),
    )
    stranger = compact(changed(tested(), "deferred_to_gate", []))
    add(
        "promotion_other_b",
        "acceptance_run_mismatch",
        value=changed(doc, "inputs.custos_runtime_acceptance", embed(stranger)),
    )
    add("promotion_bad_a", INVALID, value=changed(doc, "inputs.crucible_acceptance", embed("{}")))
    binding = "candidate_binding_mismatch"
    other = "sha256:" + "b" * 64
    for when in ("before", "after"):
        add(
            "promotion_manifest_" + when,
            binding,
            value=changed(doc, "invariants.manifest_digest_" + when, other),
        )
    add(
        "promotion_publication",
        binding,
        value=changed(doc, "inputs.publication.sha256", "1" * 64),
    )
    add(
        "promotion_candidate",
        binding,
        value=changed(doc, "candidate.source_revision", "1" * 40),
    )
    add("promotion_approval", "approval_invalid", value=changed(doc, "approval.approvers", []))
    window = "receipt_validity_window_invalid"
    add("promotion_outlives_b", window, value=changed(doc, "expires_at", "2026-10-30T00:00:00Z"))
    add("promotion_too_early", window, value=changed(doc, "promoted_at", "2026-09-29T23:59:59Z"))
    add("promotion_too_late", window, value=changed(doc, "promoted_at", "2026-10-29T00:00:00Z"))
    add("promotion_last_second", now="2026-10-28T23:59:59Z")
    add("promotion_expiry", "promotion_receipt_expired", now="2026-10-29T00:00:00Z")
    add("promotion_ahead_300", now="2026-09-30T11:55:00Z")
    add("promotion_ahead_301", "timestamp_in_future", now="2026-09-30T11:54:59Z")
    add(
        "promotion_approval_ahead",
        "timestamp_in_future",
        value=changed(doc, "approval.approved_at", "2026-10-01T00:05:01Z"),
    )
    return cases


# Members whose value may differ from the case it is taken from. The wrong value
# given here is refused for its shape.
FREE = {
    "actor": "two words",
    "line": "two\nlines",
    "size": 0,
    "sha": "A" * 64,
    "digest": "a" * 64,
    "revision": "b" * 41,
    "time": "2026-10-01T00:00:00+00:00",
    "uuid": ZERO_ID,
    "base64": "not base64",
}
SHAPES = {
    "sequence": "size",
    "entries_commit": "revision",
    "entries_author": "actor",
    "reference": "digest",
    "engine_version": "actor",
    "environment_id": "actor",
    "signing_key_id": "actor",
    "run_attempt": "size",
    "control": "size",
    "live": "size",
    "sim": "size",
    "size_bytes": "size",
    "triggering_actor": "actor",
    "path": "actor",
    "acceptance_run_id": "uuid",
    "receipt_base64": "base64",
    "sigstore_bundle_base64": "base64",
    "source_revision": "revision",
    "source_revision_file": "revision",
    "revision_label": "revision",
    "revision": "revision",
    "manifest_digest": "digest",
    "manifest_digest_before": "digest",
    "manifest_digest_after": "digest",
    "config_digest": "digest",
    "index_digest": "digest",
    "digest": "digest",
    "fixture_set_digest": "digest",
    "server_image_digest": "digest",
    "builder_image_digest": "digest",
}

# Where to start in each case. A team-signed case adds only another issuer, and a list
# with an entry only that entry.
BASES = {
    "declaration_valid": [],
    "list_empty": [],
    "match_candidate_digest": ["entries", 0],
    "match_source_revision": ["entries", 0],
    "match_receipt_a": ["entries", 0],
    "receipt_a_valid": [],
    "receipt_b_valid": [],
    "promotion_valid": [],
    "issuer_team_signed": ["issuer"],
}


def wrong(path: list, value) -> list:
    """Values that the member at this path may not have, one for each rule about it."""
    name = path[-1]
    if name == "same_person":
        return ["true"]
    if isinstance(value, bool):
        return [not value]
    if isinstance(value, list):
        # Commands and layers may repeat. Entries, approvers and deferred checks may be empty.
        repeated = [] if name in ("commands", "layers") or not value else [value + value]
        empty = [] if name in ("entries", "approvers", "deferred_to_gate") else [[]]
        return ["none", *repeated, *empty]
    if isinstance(value, int):
        return [0, str(value), 2**64] if name in SHAPES else [value + 1]
    if path[-2:] == ["publication", "receipt_id"] or name == "command":
        return [FREE["line"], "", "x" * 501, 7]
    if name in SHAPES:
        return [FREE[SHAPES[name]], value + "\n", 7]
    if name.endswith("sha256"):
        return [FREE["sha"], value[:-1], value + "\n", 7]
    if name.endswith("_at"):
        return [FREE["time"], value + "\n", 7]
    return [value + "-other", value + "\n", 7]


def altered(vectors: list[dict]) -> list[dict]:
    """Each rule about the shape of one member, as one change to a case above."""
    documents = {row["name"]: row["document_utf8"] for row in vectors if "document_utf8" in row}
    rows = []

    def walk(case: str, path: list, node) -> None:
        member = "".join(f"/{part}" for part in path)
        if isinstance(node, dict):
            if path:
                rows.append({"case": case, "member": member, "set": []})
            rows.append({"case": case, "member": member + "/unknown", "set": True})
            for name, value in sorted(node.items()):
                rows.append({"case": case, "member": f"{member}/{name}", "remove": True})
                walk(case, [*path, name], value)
            return
        rows.extend({"case": case, "member": member, "set": value} for value in wrong(path, node))
        if isinstance(node, list) and node:
            # The first member stands for the others: every list here has one kind of member.
            if isinstance(node[0], dict):
                walk(case, [*path, 0], node[0])
            else:
                bad = {"layers": FREE["digest"], "approvers": FREE["actor"]}.get(
                    path[-1], FREE["line"]
                )
                rows.append({"case": case, "member": member + "/0", "set": bad})

    for case, start in BASES.items():
        document = json.loads(documents[case])
        for part in start:
            document = document[part]
        walk(case, start, document)
    return rows


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    vectors = declarations() + revocations() + acceptances() + pairs() + promotions()
    suite = {
        "schema_version": 1,
        "contract_id": "alephain.custos.runtime_admission.v1",
        "contract_revision": 1,
        "scope": "Input parsing, binding, issuer, pairing, clock and revocation decisions only. "
        "A signer is what an already verified signature proves. No signature is verified and no "
        "missing file is decided here: both are for the code that loads the documents.",
        "startup_reasons": REASONS,
        "live_gate_codes": GATE_CODES,
        "revocation_order": list(SUBJECT),
        "vectors": vectors,
        "altered": {
            "rule": "Take document_utf8 of the named case, set or remove the member that the JSON "
            "Pointer names, and decode the result. Each is refused with document_shape_differs.",
            "changes": altered(vectors),
        },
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
