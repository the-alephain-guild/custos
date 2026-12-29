"""Read the control plane owner's signed fixture set from its OCI layout.

The digest is the one supplied for the run; every blob is checked against it before
anything is used. Whether the set may support a receipt depends on its profile:
only a `published` set may, and only after its signature was verified upstream.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from acceptance.runtime import wire

PUBLISHED = "published"
LOCAL = "local_test"
CONFIG_TYPE = "application/vnd.alephain.runtime-fixtures.config.v1+json"
CONTRACT_INDEX = "docs/authority/contract-revisions-v1.json"
CONTRACT_PINS = "docs/authority/vendor/contract-pins-v1.json"
INPUT_TYPE = "application/vnd.alephain.runtime-fixtures.input.v1+json"
ARTIFACTS = "development-artifacts/"
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_MAX_BLOB = 64 * 1024 * 1024


class FixtureError(ValueError):
    """The fixture set is missing, damaged, out of date or not the expected one."""


@dataclass(frozen=True)
class Case:
    id: str
    subject: str
    envelope: bytes
    expect: str
    reason_code: str | None
    message: str | None

    @property
    def event(self) -> dict[str, Any]:
        return wire.event_of(self.envelope)[1]

    @property
    def command(self) -> dict[str, Any]:
        return self.event["payload"]

    @property
    def fingerprint(self) -> str:
        return wire.command_fingerprint(self.subject, wire.event_of(self.envelope)[0])


@dataclass(frozen=True)
class FixtureSet:
    digest: str
    profile: str
    source_revision: str
    contracts: Mapping[str, Mapping[str, Any]]
    test_public_keys: Mapping[str, str]
    cases: Mapping[str, Case]
    artifacts: Mapping[str, bytes]

    def __getitem__(self, case_id: str) -> Case:
        try:
            return self.cases[case_id]
        except KeyError:
            raise FixtureError(f"the fixture set has no case {case_id!r}") from None

    @property
    def producer(self) -> str:
        """The repository that published the development artifact in this set."""
        receipts = [
            json.loads(content)["producer_repository"]
            for path, content in self.artifacts.items()
            if path.startswith("receipts/sha256/")
        ]
        if len(set(receipts)) != 1:
            raise FixtureError("the fixture set needs development artifacts of one producer")
        return str(receipts[0])


def _blob(layout: Path, digest: object) -> bytes:
    if not isinstance(digest, str) or _DIGEST.fullmatch(digest) is None:
        raise FixtureError("a fixture descriptor has no SHA-256 digest")
    path = layout / "blobs" / "sha256" / digest[7:]
    if path.is_symlink() or not path.is_file() or path.stat().st_size > _MAX_BLOB:
        raise FixtureError(f"fixture blob {digest} is missing or not a regular file")
    content = path.read_bytes()
    if wire.sha256(content) != digest[7:]:
        raise FixtureError(f"fixture blob {digest} differs from its digest")
    return content


def _object(raw: bytes, label: str) -> dict[str, Any]:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        found = dict(pairs)
        if len(found) != len(pairs):
            raise FixtureError(f"{label} repeats a key")
        return found

    try:
        value = json.loads(raw, object_pairs_hook=unique)
    except ValueError as error:
        raise FixtureError(f"{label} is not JSON") from error
    if not isinstance(value, dict):
        raise FixtureError(f"{label} is not an object")
    return value


def _instant(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def read(layout: Path, digest: str, *, now: datetime | None = None) -> FixtureSet:
    """Return the set with this manifest digest, checking every byte on the way."""
    try:
        return _read(layout, digest, now or datetime.now(UTC))
    except (AttributeError, KeyError, OSError, TypeError) as error:
        raise FixtureError(f"malformed fixture set: {type(error).__name__}") from error


def _read(layout: Path, digest: str, now: datetime) -> FixtureSet:
    manifest = _object(_blob(layout, digest), "fixture manifest")
    if manifest["config"]["mediaType"] != CONFIG_TYPE:
        raise FixtureError("the artifact is not a runtime fixture set")
    config = _object(_blob(layout, manifest["config"]["digest"]), "fixture config")
    profile = config["profile"]
    if config["schema_version"] != 1 or profile not in {PUBLISHED, LOCAL}:
        raise FixtureError("unsupported fixture set version or profile")
    window = config["window"]
    if not _instant(window["start"]) <= now < _instant(window["end"]):
        raise FixtureError(f"the fixture window {window['start']} to {window['end']} is not open")
    layers = [layer["digest"] for layer in manifest["layers"]]
    if any(layer["mediaType"] != INPUT_TYPE for layer in manifest["layers"]) or layers != [
        item["digest"] for item in config["files"]
    ]:
        raise FixtureError("the fixture layers differ from the config's file list")
    files = {item["path"]: _blob(layout, item["digest"]) for item in config["files"]}
    if len(files) != len(layers):
        raise FixtureError("the fixture config repeats a path")
    cases = {}
    for item in config["cases"]:
        refusal = item.get("refusal", {})
        cases[item["id"]] = Case(
            id=item["id"],
            subject=item["subject"],
            envelope=files[item["file"]],
            expect=item["expect"],
            reason_code=refusal.get("reason_code"),
            message=refusal.get("message"),
        )
    if len(cases) != len(config["cases"]):
        raise FixtureError("the fixture config repeats a case")
    return FixtureSet(
        digest=digest,
        profile=profile,
        source_revision=config["source_revision"],
        contracts=config["contracts"],
        test_public_keys=config["test_public_keys"],
        cases=cases,
        artifacts={
            path.removeprefix(ARTIFACTS): content
            for path, content in files.items()
            if path.startswith(ARTIFACTS)
        },
    )


def require_contracts(fixture_set: FixtureSet, candidate: Path) -> None:
    """Refuse a set whose messages follow other contract bytes than the candidate's.

    Both sides register their contracts by the owner's path. The revision and every
    file have to agree; a later revision is no more acceptable than an earlier one.
    """
    if not fixture_set.contracts:
        raise FixtureError("the fixture set names no contracts")
    own = _object((candidate / CONTRACT_INDEX).read_bytes(), "contract index")["contracts"]
    pinned = _object((candidate / CONTRACT_PINS).read_bytes(), "contract pins")["contracts"]
    for name, stated in fixture_set.contracts.items():
        row, path_field, local_field = own.get(name), "path", "path"
        if row is None:
            row, path_field, local_field = pinned.get(name), "producer_path", "local_path"
        if row is None:
            raise FixtureError(f"the candidate does not register {name}")
        if row["revision"] != stated["revision"]:
            raise FixtureError(
                f"{name}: fixtures use revision {stated['revision']}, the candidate {row['revision']}"
            )
        held = {}
        for asset in row["assets"]:
            digest = wire.sha256((candidate / asset[local_field]).read_bytes())
            held[asset[path_field]] = f"sha256:{digest}"
        if held != stated["inputs"]:
            raise FixtureError(f"{name}: the same revision has other files in the candidate")
