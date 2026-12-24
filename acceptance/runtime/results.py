"""The result file of one platform's run, and the check a receipt needs of it."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from acceptance.runtime.matrix import SCENARIOS

KIND = "custos.runtime-self-acceptance-result.v1"
PASSED, FAILED, NOT_RUN = "passed", "failed", "not_run"
FIELDS = {
    "schema_version", "kind", "acceptance_run_id", "candidate", "fixture_set", "environment", "declared",
    "started_at", "finished_at", "scenarios",
}  # fmt: skip
SCENARIO_FIELDS = {"id", "status", "observations", "failure", "started_at", "finished_at"}
CANDIDATE_FIELDS = {"index_digest", "source_revision", "platform", "image"}
_INSTANT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")


class ResultError(ValueError):
    """A result file cannot support a receipt."""


def _require(condition: object, message: str) -> None:
    if not condition:
        raise ResultError(message)


def render(document: Mapping[str, Any]) -> bytes:
    return json.dumps(document, indent=2, sort_keys=True, ensure_ascii=True).encode() + b"\n"


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found = dict(pairs)
    _require(len(found) == len(pairs), "the result file repeats a key")
    return found


def parse(raw: bytes) -> dict[str, Any]:
    """The document, if its shape is exactly this version's. Says nothing of its verdict."""
    try:
        document = json.loads(raw, object_pairs_hook=_pairs)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ResultError("the result file is not JSON") from error
    _require(isinstance(document, dict) and set(document) == FIELDS, "result fields differ")
    _require(document["schema_version"] == 1 and document["kind"] == KIND, "unsupported result")
    _require(
        isinstance(document["candidate"], dict) and set(document["candidate"]) == CANDIDATE_FIELDS,
        "result candidate fields differ",
    )
    _require(
        isinstance(document["fixture_set"], dict)
        and set(document["fixture_set"]) == {"digest", "profile"},
        "result fixture set fields differ",
    )
    _require(
        isinstance(document["declared"], dict)
        and set(document["declared"]) == {"runtime", "capability_contract_digest"},
        "result declared runtime fields differ",
    )
    _require(isinstance(document["scenarios"], list), "result scenarios are not a list")
    for row in document["scenarios"]:
        _require(isinstance(row, dict) and set(row) == SCENARIO_FIELDS, "scenario fields differ")
        _require(row["status"] in {PASSED, FAILED, NOT_RUN}, "unknown scenario status")
    for field in ("started_at", "finished_at"):
        _require(
            isinstance(document[field], str) and _INSTANT.fullmatch(document[field]),
            f"result {field} is not a UTC second",
        )
    _require(document["started_at"] <= document["finished_at"], "the run ended before it began")
    return document


def require_complete(
    document: Mapping[str, Any], required: Sequence[str] = tuple(SCENARIOS)
) -> None:
    """Refuse unless every scenario of the matrix is there once and passed."""
    ids = [row["id"] for row in document["scenarios"]]
    _require(len(set(ids)) == len(ids), "a scenario is listed twice")
    missing = sorted(set(required) - set(ids))
    unknown = sorted(set(ids) - set(required))
    _require(not missing, f"scenarios are missing: {', '.join(missing)}")
    _require(not unknown, f"scenarios are not in the matrix: {', '.join(unknown)}")
    failed = [row["id"] for row in document["scenarios"] if row["status"] != PASSED]
    _require(not failed, f"scenarios did not pass: {', '.join(failed)}")
    _require(document["declared"]["runtime"], "the image did not declare exactly one runtime")
    for row in document["scenarios"]:
        _require(row["failure"] is None, f"scenario {row['id']} passed with a failure")
        _require(
            isinstance(row["observations"], list) and row["observations"],
            f"scenario {row['id']} passed without an observation",
        )
