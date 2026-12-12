"""Wire contracts for runtime declarations and revocation snapshots.

Parsing supplies no signature, freshness or admission verdict. Verify the signed
bytes independently and apply the deployment's clock and durable sequence floor.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from jsonschema import Draft202012Validator

Schema = dict[str, Any]
CANDIDATE_REPOSITORY = "ghcr.io/the-alephain-guild/custos"
PLATFORMS = ["linux/amd64", "linux/arm64"]
RECEIPT_KINDS = ("receipt_b", "receipt_a", "promotion_receipt")
PRIORITY = ("candidate_digest", "source_revision", *RECEIPT_KINDS)


class InputError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def closed(**fields: Schema) -> Schema:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(fields),
        "properties": fields,
    }


def text(pattern: str) -> Schema:
    return {"type": "string", "pattern": "^" + pattern + "$", "not": {"pattern": r"[\r\n]"}}


def document(name: str, title: str, version: int, body: Schema) -> Schema:
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": f"https://custos.alchymia.dev/contracts/v1/{name}_v{version}.schema.json",
        "title": title,
        "x-contract-id": f"alephain.custos.{name}.v{version}",
        "x-contract-revision": 1,
        **body,
    }


def nonempty_set(items: Schema) -> Schema:
    return {"type": "array", "minItems": 1, "uniqueItems": True, "items": items}


SHA = text("[0-9a-f]{64}")
DIGEST = text("sha256:[0-9a-f]{64}")
REVISION = text("[0-9a-f]{40}")
UTC_TIME = text(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?Z")
RUN_ID = {
    **text("[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"),
    "allOf": [{"not": {"const": "00000000-0000-0000-0000-000000000000"}}],
}
RELATIVE_PATH = text(r"([a-zA-Z0-9_-][a-zA-Z0-9._-]*/)*[a-zA-Z0-9_-][a-zA-Z0-9._-]*")
ACTOR = text(r"[^ \t\r\n/]+")
POSITIVE = {"type": "integer", "minimum": 1, "maximum": 2**64 - 1}


def candidate() -> Schema:
    return closed(
        repository={"const": CANDIDATE_REPOSITORY},
        digest=DIGEST,
        source_revision=REVISION,
        publication_receipt_sha256=SHA,
        platforms={"const": PLATFORMS},
    )


def target_runtime() -> Schema:
    return closed(
        trading_modes={
            **nonempty_set({"enum": ["sandbox", "testnet", "live"]}),
            "contains": {"const": "live"},
        },
        engine={"const": "nautilus"},
        engine_version=text("[A-Za-z0-9.+!_-]{1,64}"),
        platforms=nonempty_set({"enum": PLATFORMS}),
        capability_contract_digest=SHA,
        safety_policy_schema={"const": "RunnerAggregateCapPolicyV1"},
        environment_id=text(r"[^ \t\r\n]+"),
    )


def declaration_schema() -> Schema:
    # A declaration contains inputs only. Its version belongs to the contract.
    reference = text(
        r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+"
        r"(:[0-9]+)?(/[a-z0-9]+(([._]|__|-+)[a-z0-9]+)*)+@sha256:[0-9a-f]{64}"
    )
    return document(
        "runtime_candidate_declaration",
        "RuntimeCandidateDeclarationV1",
        1,
        closed(
            candidate=candidate(),
            publication_receipt=closed(path=RELATIVE_PATH, sha256=SHA),
            acceptance_run_id=RUN_ID,
            fixture_set=closed(reference=reference, digest=DIGEST),
            target_runtime=target_runtime(),
        ),
    )


def revocation_schema() -> Schema:
    entry = {
        "oneOf": [
            closed(kind={"const": "candidate_digest"}, value=DIGEST),
            closed(kind={"const": "source_revision"}, value=REVISION),
            closed(kind={"enum": list(RECEIPT_KINDS)}, value=SHA),
        ]
    }
    return document(
        "runtime_admission_revocation_list",
        "RuntimeAdmissionRevocationListV1",
        1,
        closed(
            schema_version={"const": 1},
            entries_commit=REVISION,
            entries_author=ACTOR,
            triggering_actor=ACTOR,
            sequence=POSITIVE,
            issued_at=UTC_TIME,
            expires_at=UTC_TIME,
            entries={"type": "array", "uniqueItems": True, "items": entry},
        ),
    )


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for name, value in pairs:
        if name in result:
            raise InputError("document_duplicate_key")
        result[name] = value
    return result


def _reject_number(_value: str) -> None:
    raise InputError("document_shape_differs")


def parse_document(raw: bytes, schema: Schema) -> dict[str, Any]:
    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique,
            parse_constant=_reject_number,
            parse_float=_reject_number,
        )
        if not isinstance(value, dict) or not Draft202012Validator(schema).is_valid(value):
            raise InputError("document_shape_differs")
    except InputError:
        raise
    except (ValueError, RecursionError) as error:
        raise InputError("document_shape_differs") from error
    return value


def parse_declaration(raw: bytes) -> dict[str, Any]:
    value = parse_document(raw, declaration_schema())
    if value["candidate"]["publication_receipt_sha256"] != value["publication_receipt"]["sha256"]:
        raise InputError("candidate_binding_mismatch")
    fixtures = value["fixture_set"]
    if fixtures["reference"].rsplit("@", 1)[1] != fixtures["digest"]:
        raise InputError("fixture_set_mismatch")
    return value


def utc_time(value: str) -> datetime:
    try:
        return datetime.fromisoformat(value)
    except ValueError as error:
        raise InputError("document_shape_differs") from error


@dataclass(frozen=True, slots=True)
class RevocationList:
    sequence: int
    issued_at: datetime
    expires_at: datetime
    entries: frozenset[tuple[str, str]]
    entries_commit: str
    entries_author: str
    triggering_actor: str

    def current_issue(self, *, now: datetime, high_water: int) -> str | None:
        """Check a startup snapshot without reading or mutating persistent state."""
        if type(high_water) is not int or not 0 <= high_water <= POSITIVE["maximum"]:
            raise InputError("revocation_state_unreadable")
        if now.utcoffset() is None:
            raise ValueError("an offset-aware clock is required")
        if self.sequence < high_water:
            return "revocation_sequence_rollback"
        if self.issued_at - now.astimezone(UTC) > timedelta(minutes=5):
            return "timestamp_in_future"
        if now >= self.expires_at:
            return "revocation_list_expired"
        return None

    def match(
        self,
        *,
        candidate_digest: str,
        source_revision: str,
        receipt_b: str,
        receipt_a: str,
        promotion_receipt: str,
    ) -> str | None:
        """Return the highest priority match, independent of entry ordering."""
        values = (candidate_digest, source_revision, receipt_b, receipt_a, promotion_receipt)
        shapes = (DIGEST, REVISION, SHA, SHA, SHA)
        if not all(
            Draft202012Validator(shape).is_valid(value)
            for shape, value in zip(shapes, values, strict=True)
        ):
            raise InputError("document_shape_differs")
        for kind, value in zip(PRIORITY, values, strict=True):
            if (kind, value) in self.entries:
                return "revoked_" + kind
        return None


def parse_revocation_list(raw: bytes) -> RevocationList:
    value = parse_document(raw, revocation_schema())
    issued = utc_time(value["issued_at"])
    expires = utc_time(value["expires_at"])
    if not timedelta() < expires - issued <= timedelta(hours=72):
        raise InputError("revocation_window_invalid")
    return RevocationList(
        sequence=value["sequence"],
        issued_at=issued,
        expires_at=expires,
        entries=frozenset((e["kind"], e["value"]) for e in value["entries"]),
        entries_commit=value["entries_commit"],
        entries_author=value["entries_author"],
        triggering_actor=value["triggering_actor"],
    )
