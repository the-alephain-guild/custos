"""Runtime admission inputs are closed, independently versioned wire contracts."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from custos.contracts import runtime_admission_inputs as inputs

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 10, 1, tzinfo=UTC)
DIGEST = "sha256:" + "a" * 64
REVISION = "b" * 40
SHA = "c" * 64


def encode(data):
    return json.dumps(data, separators=(",", ":")).encode()


def declaration():
    return {
        "candidate": {
            "repository": "ghcr.io/the-alephain-guild/custos",
            "digest": DIGEST,
            "source_revision": REVISION,
            "publication_receipt_sha256": SHA,
            "platforms": ["linux/amd64", "linux/arm64"],
        },
        "publication_receipt": {"path": "docs/authority/publication.json", "sha256": SHA},
        "acceptance_run_id": "10000000-0000-4000-8000-000000000001",
        "fixture_set": {
            "reference": "ghcr.io/example/runtime-fixtures@" + DIGEST,
            "digest": DIGEST,
        },
        "target_runtime": {
            "trading_modes": ["sandbox", "testnet", "live"],
            "engine": "nautilus",
            "engine_version": "2.0.0rc5+sodex.3",
            "platforms": ["linux/amd64"],
            "capability_contract_digest": SHA,
            "safety_policy_schema": "RunnerAggregateCapPolicyV1",
            "environment_id": "example",
        },
    }


def revocations():
    return {
        "schema_version": 1,
        "entries_commit": REVISION,
        "entries_author": "example",
        "triggering_actor": "operator",
        "sequence": 17,
        "issued_at": "2026-10-01T00:00:00Z",
        "expires_at": "2026-10-04T00:00:00Z",
        "entries": [],
    }


def test_schemas_are_registered_and_reproducible():
    entries = json.loads((ROOT / "authority-manifest.json").read_bytes())["authority_documents"]
    contracts = json.loads((ROOT / "docs/authority/contract-revisions-v1.json").read_bytes())[
        "contracts"
    ]
    for schema, value in (
        (inputs.declaration_schema(), declaration()),
        (inputs.revocation_schema(), revocations()),
    ):
        Draft202012Validator.check_schema(schema)
        Draft202012Validator(schema).validate(value)
        index = contracts[schema["x-contract-id"]]
        assert index["revision"] == schema["x-contract-revision"]
        assert json.loads((ROOT / index["schema_path"]).read_bytes()) == schema
        assert any(
            row["path"] == index["schema_path"] and row["contract_only"] is True for row in entries
        )


@pytest.mark.parametrize(
    "factory,parse",
    [
        (declaration, lambda raw: inputs.parse_declaration(raw)),
        (revocations, lambda raw: inputs.parse_revocation_list(raw)),
    ],
)
def test_closed_top_level(factory, parse):
    doc = factory()
    parse(encode(doc))
    for k in doc:
        with pytest.raises(inputs.InputError):
            parse(encode({name: value for name, value in doc.items() if name != k}))
    for extra in ("approved", "status", "unknown"):
        with pytest.raises(inputs.InputError):
            parse(encode(dict(doc, **{extra: True})))
    with pytest.raises(inputs.InputError, match="document_duplicate_key"):
        parse(b'{"extra":1,"extra":2}')


@pytest.mark.parametrize(
    "key,field,value",
    [
        ("candidate", "repository", "ghcr.io/example/custos"),
        ("candidate", "platforms", ["linux/amd64"]),
        ("candidate", "source_revision", "A" * 40),
        ("candidate", "digest", "a" * 64),
        ("candidate", "digest", DIGEST + "\n"),
        ("fixture_set", "reference", "ghcr.io/example/fixtures:latest"),
        ("fixture_set", "reference", "ghcr.io/example/fixtures:latest@" + DIGEST),
        ("fixture_set", "reference", "layout/path@" + DIGEST),
        ("fixture_set", "digest", "sha256:" + "b" * 64),
        ("fixture_set", "promotable", False),
        ("target_runtime", "platforms", []),
        ("target_runtime", "platforms", ["linux/arm64"] * 2),
        ("target_runtime", "trading_modes", ["testnet"]),
        ("target_runtime", "engine", "unknown"),
        ("target_runtime", "capability_contract_digest", DIGEST),
        ("target_runtime", "environment_id", ""),
        ("publication_receipt", "sha256", "d" * 64),
        ("publication_receipt", "path", "/tmp/input.json"),
        ("publication_receipt", "path", "docs/../input.json"),
    ],
)
def test_declaration_refuses_bad_identity_or_unbound_inputs(key, field, value):
    doc = declaration()
    doc[key][field] = value
    with pytest.raises(inputs.InputError):
        inputs.parse_declaration(encode(doc))


@pytest.mark.parametrize(
    "value", ["", "00000000-0000-0000-0000-000000000000", "AAAAAAAA-1111-4111-8111-111111111111"]
)
def test_run_id_is_a_canonical_nonzero_uuid(value):
    with pytest.raises(inputs.InputError):
        inputs.parse_declaration(encode(dict(declaration(), acceptance_run_id=value)))


@pytest.mark.parametrize(
    "path", ["candidate", "fixture_set", "target_runtime", "publication_receipt"]
)
def test_rejects_duplicate_bindings_before_decoding(path):
    marker = encode(path) + b":{"
    raw = encode(declaration()).replace(marker, marker + b'"x":true,"x":false,')
    with pytest.raises(inputs.InputError, match="document_duplicate_key"):
        inputs.parse_declaration(raw)


@pytest.mark.parametrize("bad", [True, 0, -1, "17", 17.0, None])
def test_sequence_is_a_positive_integer(bad):
    with pytest.raises(inputs.InputError):
        inputs.parse_revocation_list(encode(dict(revocations(), sequence=bad)))


def test_time_and_high_water_boundaries():
    doc = revocations()
    parsed = inputs.parse_revocation_list(encode(doc))
    assert parsed.sequence == 17
    assert parsed.current_issue(now=NOW, high_water=17) is None
    assert parsed.current_issue(now=NOW - timedelta(minutes=5), high_water=0) is None
    assert (
        parsed.current_issue(now=NOW - timedelta(minutes=5, seconds=1), high_water=0)
        == "timestamp_in_future"
    )
    assert parsed.current_issue(now=NOW, high_water=18) == "revocation_sequence_rollback"
    assert parsed.current_issue(now=NOW + timedelta(hours=72, seconds=-1), high_water=0) is None
    assert (
        parsed.current_issue(now=NOW + timedelta(hours=72), high_water=0)
        == "revocation_list_expired"
    )
    for invalid in ("2026-10-04T00:00:01Z", doc["issued_at"], "2026-09-30T00:00:00Z"):
        with pytest.raises(inputs.InputError, match="revocation_window_invalid"):
            inputs.parse_revocation_list(encode(dict(doc, expires_at=invalid)))


def test_each_revocation_kind_and_precedence():
    values = {
        "candidate_digest": DIGEST,
        "source_revision": REVISION,
        "receipt_b": "b" * 64,
        "receipt_a": "a" * 64,
        "promotion_receipt": "e" * 64,
    }
    entries = [{"kind": k, "value": v} for k, v in reversed(values.items())]
    for k in values:
        doc = dict(revocations(), entries=entries)
        parsed = inputs.parse_revocation_list(encode(doc))
        assert parsed.match(**values) == "revoked_" + k
        entries.pop()
    assert inputs.parse_revocation_list(encode(revocations())).match(**values) is None


@pytest.mark.parametrize(
    "entries",
    [
        [{"kind": "candidate_digest", "value": SHA}],
        [{"kind": "receipt_a", "value": DIGEST}],
        [{"kind": "source_revision", "value": REVISION.upper()}],
        [{"kind": "any", "value": SHA}],
        [{"kind": "receipt_b", "value": SHA}] * 2,
        [{"kind": "receipt_b", "value": SHA, "extra": True}],
    ],
)
def test_invalid_revocation_entries(entries):
    with pytest.raises(inputs.InputError):
        inputs.parse_revocation_list(encode(dict(revocations(), entries=entries)))


@pytest.mark.parametrize("bad", [-1, True, None, 1.0, 2**64])
def test_invalid_sequence_floor_never_becomes_zero(bad):
    value = inputs.parse_revocation_list(encode(revocations()))
    with pytest.raises(inputs.InputError, match="revocation_state_unreadable"):
        value.current_issue(now=NOW, high_water=bad)


@pytest.mark.parametrize(
    "field", ["candidate_digest", "source_revision", "receipt_a", "receipt_b", "promotion_receipt"]
)
def test_a_missing_comparison_value_cannot_mean_not_revoked(field):
    values = dict(
        candidate_digest=DIGEST,
        source_revision=REVISION,
        receipt_a=SHA,
        receipt_b=SHA,
        promotion_receipt=SHA,
    )
    values[field] = ""
    value = inputs.parse_revocation_list(encode(revocations()))
    with pytest.raises(inputs.InputError, match="document_shape_differs"):
        value.match(**values)


@pytest.mark.parametrize(
    "bad",
    [
        "2026-02-30T00:00:00Z",
        "2026-10-01T24:00:00Z",
        "2026-10-01T00:00:00",
        "2026-10-01T00:00:00+02:00",
        "2026-10-01T00:00:00.0000001Z",
    ],
)
def test_issue_time_requires_a_real_utc_timestamp(bad):
    with pytest.raises(inputs.InputError, match="document_shape_differs"):
        inputs.parse_revocation_list(encode(dict(revocations(), issued_at=bad)))


def test_entry_duplicate_and_same_digest_different_kind():
    row = {"kind": "receipt_b", "value": SHA}
    wire = encode(dict(revocations(), entries=[row]))
    duplicate = wire.replace(b'"kind":', b'"kind":"receipt_a","kind":')
    with pytest.raises(inputs.InputError, match="document_duplicate_key"):
        inputs.parse_revocation_list(duplicate)
    assert (
        inputs.parse_revocation_list(wire).match(
            candidate_digest=DIGEST,
            source_revision=REVISION,
            receipt_b="e" * 64,
            receipt_a=SHA,
            promotion_receipt=SHA,
        )
        is None
    )


def test_declared_digest_is_not_authority_for_another_reference():
    value = declaration()
    assert inputs.parse_declaration(encode(value)) == value
    value["fixture_set"]["digest"] = "sha256:" + "b" * 64
    with pytest.raises(inputs.InputError, match="fixture_set_mismatch"):
        inputs.parse_declaration(encode(value))
