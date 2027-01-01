"""Read the control plane owner's signed fixture set from its OCI layout.

The digest is the one supplied for the run; every blob is checked against it before
anything is used. Whether the set may support a receipt depends on its profile:
only a `published` set may, and only after its signature was verified upstream.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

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


@dataclass(frozen=True, repr=False)
class LiveRelease:
    """Private inputs for the one scenario that must verify a published strategy."""

    files: Mapping[str, bytes]
    response: dict[str, Any]
    policy_key: str

    def blobs(self) -> tuple[bytes, ...]:
        binding = self.response["strategy_release_material"]["artifact_binding"]
        return (
            self.files["strategy.whl"],
            self.files["bundle.json"],
            binding["release_statement_canonical_json"].encode("utf-8"),
        )


@dataclass(frozen=True)
class FixtureSet:
    digest: str
    profile: str
    source_revision: str
    contracts: Mapping[str, Mapping[str, Any]]
    test_public_keys: Mapping[str, str]
    cases: Mapping[str, Case]
    artifacts: Mapping[str, bytes]
    release: LiveRelease | None = None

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
    except (AttributeError, KeyError, OSError, TypeError, binascii.Error) as error:
        # This runs before disclosure filtering. Do not include private input values.
        raise FixtureError(f"malformed fixture set: {type(error).__name__}") from None


def live_release(
    cases: Mapping[str, Case], files: Mapping[str, bytes], references: object
) -> LiveRelease:
    """Check the selected bytes before handing them to the runner for verification."""
    required = {
        "material.json",
        "strategy.whl",
        "bundle.json",
        "policy.json",
        "policy.pub",
        "root.json",
    }
    if set(files) != required or not all(files.values()):
        raise FixtureError("the published fixture set needs the complete private release")
    start, policy = cases["start-live"], cases["policy-live"]
    command = start.command
    cap = policy.command["policy"]
    if (
        start.expect != "accept"
        or policy.expect != "accept"
        or command["mode"] != "live"
        or command["lifecycle_state"] != "running"
        or cap["trading_mode"] != "live"
        or any(
            command[k] != cap[k] or command[k] != cases["start"].command[k]
            for k in ("runner_id", "tenant_id")
        )
    ):
        raise FixtureError("the live command and policy must name the enrolled runner")
    material = _object(files["material.json"], "strategy release material")
    binding = material["artifact_binding"]
    snapshot = material["snapshot"]
    source = command["deployment_spec"]["artifact_source"]
    if source["kind"] != "strategy_release":
        raise FixtureError("live acceptance requires a published release")
    selected = source["snapshot"]
    artifact = wire.sha256(files["strategy.whl"])
    manifest = wire.sha256(binding["manifest_canonical_json"].encode())
    bom = wire.sha256(binding["release_bom_canonical_json"].encode())
    ref = {
        "artifact_digest": "sha256:" + artifact,
        "manifest_digest": "sha256:" + manifest,
        "bom_digest": "sha256:" + bom,
    }
    detached = binding["detached_attestation_ref"]
    if (
        not isinstance(references, list)
        or ref not in references
        or binding["artifact_ref"]["artifact_size_bytes"] != len(files["strategy.whl"])
        or selected["manifest_digest"] != manifest
        or selected["artifact_digest"] != artifact
        or selected["release_id"] != snapshot["release_id"]
        or selected["snapshot_digest"] != snapshot["snapshot_digest"]
        or binding["artifact_ref"]["artifact_sha256"] != artifact
        or binding["release_bom_digest"] != bom
        or snapshot["release_bom_digest"] != bom
        or wire.sha256(files["bundle.json"]) != detached["bundle_sha256"]
        or wire.sha256(binding["release_statement_canonical_json"].encode())
        != detached["statement_sha256"]
    ):
        raise FixtureError("the live release differs from the command or reviewed references")
    public = files["policy.pub"].strip()
    try:
        decoded = base64.b64decode(public, validate=True)
    except binascii.Error:
        raise FixtureError("invalid release policy public key") from None
    if len(decoded) != 32 or base64.b64encode(decoded) != public:
        raise FixtureError("invalid release policy public key")
    envelope = _object(files["policy.json"], "release policy")
    key = envelope["signature_key_id"]
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", key):
        raise FixtureError("invalid release policy key ID")
    if (
        envelope.get("signature_profile") != "custos-release-trust-policy-ed25519-v1-exact-bytes"
        or envelope.get("payload_encoding") != "application/json;base64url"
        or envelope.get("schema_version") != 1
    ):
        raise FixtureError("unexpected release policy envelope")
    try:
        raw = wire.b64url_decode(envelope["policy_bytes"])
        signature = wire.b64url_decode(envelope["signature"])
        if (
            wire.b64url(raw) != envelope["policy_bytes"]
            or wire.b64url(signature) != envelope["signature"]
        ):
            raise FixtureError("noncanonical release policy encoding")
        Ed25519PublicKey.from_public_bytes(decoded).verify(
            signature, b"CUSTOS-RELEASE-TRUST-POLICY-V1\0" + len(raw).to_bytes(8, "big") + raw
        )
    except (InvalidSignature, binascii.Error, KeyError, TypeError):
        raise FixtureError("invalid release policy signature") from None
    policy_doc = _object(raw, "release policy payload")
    if policy_doc["sigstore_trusted_root_sha256"] != wire.sha256(files["root.json"]):
        raise FixtureError("the release trust root differs from the policy")
    return LiveRelease(files, wire.strategy_material(start.subject, start.envelope, material), key)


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
    prefix = "live-release/"
    private = {
        name.removeprefix(prefix): content
        for name, content in files.items()
        if name.startswith(prefix)
    }
    if private and profile != PUBLISHED:
        raise FixtureError("local fixtures must not contain a private release")
    return FixtureSet(
        digest=digest,
        release=live_release(cases, private, config["strategy_refs"])
        if profile == PUBLISHED
        else None,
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
