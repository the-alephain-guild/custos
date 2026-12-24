"""Wire contracts for the two runtime acceptances and the promotion that joins them.

Nothing here verifies a signature or reads a file. A caller first verifies the
signature over the exact bytes, also for the two acceptances inside a promotion,
then passes what each signature proved to ``issuer_issue``. A missing receipt,
bundle or trusted root is the caller's to refuse, with its own reason code. Clock
and pairing rules are separate functions, so that a document that is only old can
be told apart from one that never held.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import Any

from custos.contracts.runtime_admission_inputs import (
    ACTOR,
    DIGEST,
    PLATFORMS,
    RELATIVE_PATH,
    REVISION,
    RUN_ID,
    SHA,
    UTC_TIME,
    InputError,
    Schema,
    candidate,
    closed,
    document,
    nonempty_set,
    parse_document,
    target_runtime,
    text,
    utc_time,
)

VALIDITY = timedelta(days=30)
PAIRING = timedelta(days=7)
CLOCK_SKEW = timedelta(minutes=5)
MAIN = "refs/heads/main"
GITHUB_ISSUER = "https://token.actions.githubusercontent.com"
CUSTOS = "the-alephain-guild/custos"
CRUCIBLE = "tesseract-trading-ltd/crucible-rust"
# Only receipt A can name a team key. A signer profile outside this set can be
# written down, and is always refused.
TRUSTED_ISSUER_PROFILES = frozenset({"github_oidc"})
# The runner environment as a signing certificate spells it.
CERTIFIED_RUNNERS = {"github_hosted": "github-hosted", "team_self_hosted": "self-hosted"}


@dataclass(frozen=True, slots=True)
class Role:
    name: str
    repository: str
    workflow: str
    environment: str
    mechanism: str
    runners: tuple[str, ...]

    @property
    def workflow_identity(self) -> str:
        return f"https://github.com/{self.repository}/{self.workflow}@{MAIN}"


DEPLOYED = Role(
    "crucible_acceptance",
    CRUCIBLE,
    ".github/workflows/accept-custos-runtime-candidate.yml",
    "v1-team-runtime-candidate-acceptance",
    "pull_request_review",
    ("github_hosted", "team_self_hosted"),
)
SELF = Role(
    "custos_acceptance",
    CUSTOS,
    ".github/workflows/accept-runtime-candidate.yml",
    "v1-team-runtime-self-acceptance",
    "environment_review",
    ("github_hosted",),
)
PROMOTION = Role(
    "custos_promotion",
    CUSTOS,
    ".github/workflows/promote-runtime-candidate.yml",
    "v1-team-runtime-promotion",
    "environment_review",
    ("github_hosted",),
)
# Receipt A comes from the deployment, receipt B from the runtime's own test run.
KINDS = {"receipt_a": DEPLOYED, "receipt_b": SELF}

SIZE = {"type": "integer", "minimum": 1, "maximum": 2**31 - 1}
HEAD = {"type": "integer", "minimum": 1, "maximum": 2**31 - 1}
LINE = {"type": "string", "minLength": 1, "maxLength": 500, "not": {"pattern": r"[\r\n]"}}
BASE64 = {
    "type": "string",
    "minLength": 4,
    "maxLength": 400_000,
    "pattern": "^[A-Za-z0-9+/]+={0,2}$",
    "not": {"pattern": r"[\r\n]"},
}


def issuer(role: Role) -> Schema:
    def shared(run_id: Schema, runners: tuple[str, ...]) -> dict[str, Schema]:
        # The machine that derived the receipt. A team key can sign somewhere else.
        machine = "The kind of machine that derived this receipt from its evidence."
        if role is DEPLOYED:
            machine += " With a team key, not the machine that holds the key."
        return {
            "role": {"const": role.name},
            "repository": {"const": role.repository},
            "revision": REVISION,
            "source_ref": {"const": MAIN},
            "run_id": run_id,
            "run_attempt": SIZE,
            "runner_environment": {"description": machine, "enum": list(runners)},
        }

    github = closed(
        profile={"const": "github_oidc"},
        **shared(text("[1-9][0-9]{0,19}"), role.runners),
        oidc_issuer={"const": GITHUB_ISSUER},
        workflow_file={"const": role.workflow},
        workflow_identity={"const": role.workflow_identity},
        trigger={"const": "workflow_dispatch"},
        environment={"const": role.environment},
    )
    if role is not DEPLOYED:
        return github
    team = closed(
        profile={"const": "team_kms"},
        **shared(RUN_ID, ("team_ephemeral",)),
        signing_identity={"const": "urn:alephain:receipt-issuer:crucible-acceptance-v1"},
        signing_key_id=text("[a-z0-9][a-z0-9._-]{0,127}"),
        signing_public_key_sha256=SHA,
        signature_algorithm={"const": "ecdsa_p256_sha256"},
        builder_image_digest=DIGEST,
    )
    return {"oneOf": [github, team]}


def approval(role: Role) -> Schema:
    return closed(
        mode={"enum": ["separate", "self"]},
        mechanism={"const": role.mechanism},
        policy_sha256=SHA,
        triggering_actor=ACTOR,
        approvers={"type": "array", "uniqueItems": True, "items": ACTOR},
        same_person={"type": "boolean"},
        approved_at=UTC_TIME,
    )


def _acceptance(role: Role, receipt_id: str, owner: str, scope: str, **extra: Schema) -> Schema:
    return closed(
        schema_version={"const": 2},
        receipt_id={"const": receipt_id},
        owner={"const": owner},
        acceptance_scope={"const": scope},
        status={"const": "ACCEPTED"},
        issuer=issuer(role),
        approval=approval(role),
        evidence=closed(
            commands={
                "type": "array",
                "minItems": 1,
                "items": closed(
                    command=LINE,
                    exit_code={"const": 0},
                    started_at=UTC_TIME,
                    finished_at=UTC_TIME,
                    output_sha256=SHA,
                ),
            },
            receipts=nonempty_set(closed(path=RELATIVE_PATH, sha256=SHA, size_bytes=SIZE)),
        ),
        accepted_at=UTC_TIME,
        expires_at=UTC_TIME,
        candidate=candidate(),
        observed=closed(
            index_digest=DIGEST,
            platforms=nonempty_set(
                closed(
                    platform={"enum": PLATFORMS},
                    manifest_digest=DIGEST,
                    config_digest=DIGEST,
                    layers={"type": "array", "minItems": 1, "items": DIGEST},
                    revision_label=REVISION,
                    source_revision_file=REVISION,
                )
            ),
        ),
        target_runtime=target_runtime(),
        acceptance_run_id=RUN_ID,
        fixture_set_digest=DIGEST,
        invariants=closed(
            exact_digest_reverified={"const": True},
            layers_rehashed={"const": True},
            rebuild_permitted={"const": False},
            retag_substitute_permitted={"const": False},
        ),
        **extra,
    )


def acceptance_schema() -> Schema:
    deployed = _acceptance(
        DEPLOYED,
        "CRUCIBLE-RUNTIME-CANDIDATE-DEPLOYED-ACCEPTANCE-V2",
        "crucible",
        "deployed-runtime-round-trip",
        deployment=closed(
            server_image_digest=DIGEST,
            runner_capability_manifest_sha256=SHA,
            cap_policy_sha256=SHA,
            migration_heads=closed(control=HEAD, live=HEAD, sim=HEAD),
            live_and_sim_databases_are_separate={"const": True},
        ),
        references=closed(
            custos_runtime_acceptance=closed(sha256=SHA, size_bytes=SIZE),
        ),
    )
    tested = _acceptance(
        SELF,
        "CUSTOS-RUNTIME-CANDIDATE-SELF-ACCEPTANCE-V2",
        "custos",
        "runtime-self-acceptance",
        deferred_to_gate={"type": "array", "uniqueItems": True, "items": LINE},
    )
    return document(
        "runtime_candidate_acceptance",
        "RuntimeCandidateAcceptanceV2",
        2,
        {"oneOf": [deployed, tested]},
    )


def promotion_schema() -> Schema:
    embedded = closed(
        sha256=SHA, size_bytes=SIZE, receipt_base64=BASE64, sigstore_bundle_base64=BASE64
    )
    return document(
        "runtime_candidate_promotion_receipt",
        "RuntimeCandidatePromotionReceiptV2",
        2,
        closed(
            schema_version={"const": 2},
            receipt_id={"const": "CUSTOS-RUNTIME-CANDIDATE-PROMOTION-V2"},
            status={"const": "PROMOTED_UNCHANGED"},
            issuer=issuer(PROMOTION),
            approval=approval(PROMOTION),
            candidate=candidate(),
            inputs=closed(
                publication=closed(receipt_id=LINE, sha256=SHA, size_bytes=SIZE),
                crucible_acceptance=embedded,
                custos_runtime_acceptance=embedded,
            ),
            invariants=closed(
                manifest_digest_before=DIGEST,
                manifest_digest_after=DIGEST,
                exact_digest_unchanged={"const": True},
                image_rebuilt={"const": False},
                tag_repointed={"const": False},
                registry_mutated={"const": False},
            ),
            promoted_at=UTC_TIME,
            expires_at=UTC_TIME,
            artifact_runtime_ready={"const": True},
            system_production_ready={"const": False},
        ),
    )


def _check_approval(value: dict[str, Any], *, needs_approver: bool) -> None:
    approvers = value["approvers"]
    own = not approvers or value["triggering_actor"] in approvers
    if (
        value["same_person"] != own
        or (value["mode"] == "separate" and own)
        or (needs_approver and not approvers)
    ):
        raise InputError("approval_invalid")


@dataclass(frozen=True, slots=True)
class Acceptance:
    kind: str
    value: dict[str, Any]
    sha256: str
    accepted_at: datetime
    expires_at: datetime


def parse_acceptance(raw: bytes, kind: str) -> Acceptance:
    """Decode one acceptance for the slot it was given in, and check it against itself."""
    value = parse_document(raw, acceptance_schema())
    role = KINDS[kind]
    if value["issuer"]["role"] != role.name:
        # A well-formed acceptance of the other owner cannot stand in for this one.
        raise InputError("acceptance_identities_not_distinct")
    bound, observed = value["candidate"], value["observed"]
    platforms = [row["platform"] for row in observed["platforms"]]
    revisions = {
        row[name]
        for row in observed["platforms"]
        for name in ("revision_label", "source_revision_file")
    }
    if (
        observed["index_digest"] != bound["digest"]
        or revisions != {bound["source_revision"]}
        or len(set(platforms)) != len(platforms)
    ):
        raise InputError("candidate_binding_mismatch")
    if not set(value["target_runtime"]["platforms"]) <= set(platforms):
        raise InputError("target_runtime_mismatch")
    evidence = value["evidence"]
    kept = {row["sha256"] for row in evidence["receipts"]}
    for command in evidence["commands"]:
        if utc_time(command["finished_at"]) < utc_time(command["started_at"]):
            raise InputError("document_shape_differs")
        if command["output_sha256"] not in kept:
            raise InputError("document_shape_differs")
    _check_approval(value["approval"], needs_approver=role.mechanism == "environment_review")
    utc_time(value["approval"]["approved_at"])
    accepted, expires = utc_time(value["accepted_at"]), utc_time(value["expires_at"])
    if expires - accepted != VALIDITY:
        raise InputError("receipt_validity_window_invalid")
    return Acceptance(kind, value, hashlib.sha256(raw).hexdigest(), accepted, expires)


@dataclass(frozen=True, slots=True)
class CertificateSigner:
    """What a verified signing certificate says about the run that signed."""

    issuer: str
    identity: str
    repository: str
    revision: str
    source_ref: str
    trigger: str
    runner_environment: str


@dataclass(frozen=True, slots=True)
class KeySigner:
    """The key a signature was verified with."""

    key_id: str
    public_key_sha256: str


# Role to key. Empty on purpose: no team key may sign an acceptance yet.
NO_TEAM_SIGNERS: Mapping[str, KeySigner] = MappingProxyType({})


def issuer_issue(
    stated: dict[str, Any],
    signer: CertificateSigner | KeySigner,
    mismatch: str,
    *,
    trusted_team_signers: Mapping[str, KeySigner] = NO_TEAM_SIGNERS,
) -> str | None:
    """Compare the stated issuer with the proven signer. The statement alone proves nothing.

    ``trusted_team_signers`` maps a role to the one reviewed key that may sign for it. It
    is empty, and only the deployed acceptance can ever have an entry.
    """
    if stated["profile"] == "team_kms" and stated["role"] == DEPLOYED.name:
        trusted = trusted_team_signers.get(DEPLOYED.name)
        if trusted is None:
            return "issuer_profile_not_trusted"
        named = KeySigner(stated["signing_key_id"], stated["signing_public_key_sha256"])
        return None if signer == trusted == named else mismatch
    if stated["profile"] not in TRUSTED_ISSUER_PROFILES:
        return "issuer_profile_not_trusted"
    if not isinstance(signer, CertificateSigner):
        return mismatch
    expected = CertificateSigner(
        issuer=stated["oidc_issuer"],
        identity=stated["workflow_identity"],
        repository=stated["repository"],
        revision=stated["revision"],
        source_ref=stated["source_ref"],
        trigger=stated["trigger"],
        runner_environment=CERTIFIED_RUNNERS[stated["runner_environment"]],
    )
    return None if signer == expected else mismatch


def pair_issue(deployed: Acceptance, tested: Acceptance) -> str | None:
    """Check that two acceptances describe one candidate, one run and one runtime."""
    a, b = deployed.value, tested.value
    for name, code in (
        ("candidate", "candidate_binding_mismatch"),
        ("acceptance_run_id", "acceptance_run_mismatch"),
        ("fixture_set_digest", "fixture_set_mismatch"),
        ("target_runtime", "target_runtime_mismatch"),
    ):
        if a[name] != b[name]:
            return code
    if a["references"]["custos_runtime_acceptance"]["sha256"] != tested.sha256:
        return "acceptance_run_mismatch"
    if abs(deployed.accepted_at - tested.accepted_at) > PAIRING:
        return "pairing_window_exceeded"
    return None


def acceptance_clock_issue(receipt: Acceptance, now: datetime) -> str | None:
    if now.utcoffset() is None:
        raise ValueError("an offset-aware clock is required")
    latest = max(receipt.accepted_at, utc_time(receipt.value["approval"]["approved_at"]))
    if latest - now.astimezone(UTC) > CLOCK_SKEW:
        return "timestamp_in_future"
    return receipt.kind + "_expired" if now >= receipt.expires_at else None


@dataclass(frozen=True, slots=True)
class Promotion:
    value: dict[str, Any]
    deployed: Acceptance
    deployed_raw: bytes
    deployed_bundle: bytes
    tested: Acceptance
    tested_raw: bytes
    tested_bundle: bytes
    promoted_at: datetime
    expires_at: datetime

    def clock_issue(self, now: datetime) -> str | None:
        if now.utcoffset() is None:
            raise ValueError("an offset-aware clock is required")
        latest = max(self.promoted_at, utc_time(self.value["approval"]["approved_at"]))
        if latest - now.astimezone(UTC) > CLOCK_SKEW:
            return "timestamp_in_future"
        if now >= self.expires_at:
            return "promotion_receipt_expired"
        return acceptance_clock_issue(self.deployed, now) or acceptance_clock_issue(
            self.tested, now
        )


def _embedded(row: dict[str, Any], kind: str) -> tuple[bytes, bytes]:
    try:
        raw, bundle = (
            base64.b64decode(row[name], validate=True)
            for name in ("receipt_base64", "sigstore_bundle_base64")
        )
    except (binascii.Error, ValueError) as error:
        raise InputError("document_shape_differs") from error
    if len(raw) != row["size_bytes"] or hashlib.sha256(raw).hexdigest() != row["sha256"]:
        raise InputError(kind + "_signature_invalid")
    return raw, bundle


def parse_promotion(raw: bytes) -> Promotion:
    """Decode a promotion and both embedded acceptances. All three still need signatures."""
    value = parse_document(raw, promotion_schema())
    _check_approval(value["approval"], needs_approver=True)
    bound = value["candidate"]
    digests = {value["invariants"][f"manifest_digest_{when}"] for when in ("before", "after")}
    if (
        digests != {bound["digest"]}
        or value["inputs"]["publication"]["sha256"] != bound["publication_receipt_sha256"]
    ):
        raise InputError("candidate_binding_mismatch")
    a_raw, a_bundle = _embedded(value["inputs"]["crucible_acceptance"], "receipt_a")
    b_raw, b_bundle = _embedded(value["inputs"]["custos_runtime_acceptance"], "receipt_b")
    deployed, tested = parse_acceptance(a_raw, "receipt_a"), parse_acceptance(b_raw, "receipt_b")
    issue = pair_issue(deployed, tested)
    if issue is None and deployed.value["candidate"] != bound:
        issue = "candidate_binding_mismatch"
    if issue:
        raise InputError(issue)
    promoted, expires = utc_time(value["promoted_at"]), utc_time(value["expires_at"])
    accepted = max(deployed.accepted_at, tested.accepted_at)
    if expires != min(deployed.expires_at, tested.expires_at) or not accepted <= promoted < expires:
        raise InputError("receipt_validity_window_invalid")
    return Promotion(value, deployed, a_raw, a_bundle, tested, b_raw, b_bundle, promoted, expires)
