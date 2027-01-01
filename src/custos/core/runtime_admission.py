"""Decide at startup whether this runtime image may start live deployments.

Seven inputs are needed together: a signed promotion of the image, its bundle, the trusted
root, the image and commit that the deployment expects, and the current revocation list
with its bundle. The promotion carries both acceptances it rests on. Without a decision of
``accepted`` live stays closed and every other mode works as before.

An accepted runtime is one condition among several. The signed promotion of each deployment
and the runner's risk policy are checked elsewhere and are not replaced by this.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, fields, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from custos.artifacts.sigstore_verifier import (
    _load_sigstore_bindings,
    _read_stable_regular_file,
    _trusted_root_from_bytes,
)
from custos.contracts.runtime_admission_inputs import RECEIPT_KINDS, InputError, RevocationList
from custos.core.log import get_logger
from custos.core.runtime_identity import (
    NOT_ADMITTED,
    RuntimeIdentityError,
    installed_engine_version,
    observe_runtime_identity,
    require_declared_runtime,
)
from custos.core.runtime_revocation import (
    ROLLBACK,
    STATE_FILE,
    UNREADABLE,
    VERIFIER_ERROR,
    Reading,
    look_at_list,
    read_high_water,
    read_input,
    write_high_water,
)
from custos.core.signed_admission import read_promotion, unique_members

_log = get_logger("custos.runtime-admission")

RUNTIME_SOURCE_REVISION_FILE = Path("/usr/local/share/custos/source-revision")
LINE_PREFIX = "custos-runtime-admission-v1 "
# A planned restart has to finish well inside what is left of both documents.
PREFLIGHT_MARGIN = timedelta(hours=24)
_MACHINES = {"x86_64": "linux/amd64", "aarch64": "linux/arm64"}

# The codes a decision can give, and what kind of reason each one is.
REASONS: Mapping[str, tuple[str, ...]] = {
    "absent": ("inputs_absent",),
    "incomplete": (
        "input_missing_promotion_receipt",
        "input_missing_promotion_bundle",
        "input_missing_sigstore_trusted_root",
        "input_missing_image_digest",
        "input_missing_source_revision",
        "input_missing_revocation_list",
        "input_missing_revocation_bundle",
    ),
    "aged": (
        "promotion_receipt_expired",
        "receipt_a_expired",
        "receipt_b_expired",
        "revocation_list_expired",
        # Of the preflight only: still valid, but not for long enough.
        "promotion_receipt_expiring",
        "revocation_list_expiring",
    ),
    "revoked": (
        "revoked_candidate_digest",
        "revoked_source_revision",
        "revoked_receipt_a",
        "revoked_receipt_b",
        "revoked_promotion_receipt",
    ),
}


def reason_class(code: str | None) -> str:
    if code is None:
        return "none"
    # Every other reason means that something given does not hold.
    return next((name for name, codes in REASONS.items() if code in codes), "invalid")


@dataclass(frozen=True, slots=True)
class AdmissionInputs:
    """The seven inputs, in the order in which a missing one is reported."""

    promotion_receipt: Path | None = None
    promotion_bundle: Path | None = None
    sigstore_trusted_root: Path | None = None
    image_digest: str | None = None
    source_revision: str | None = None
    revocation_list: Path | None = None
    revocation_bundle: Path | None = None

    @classmethod
    def from_environment(cls, environ: Mapping[str, str]) -> AdmissionInputs:
        """What this container was given. Blank counts as not set."""
        given: dict[str, Any] = {}
        for name, variable in ENVIRONMENT.items():
            text = environ.get(variable, "").strip()
            if text:
                given[name] = text if name in _TEXTS else Path(text)
        return cls(**given)

    def over(self, other: AdmissionInputs) -> AdmissionInputs:
        """These inputs first, and the other ones where nothing is given here."""
        return AdmissionInputs(
            *(getattr(self, row.name) or getattr(other, row.name) for row in fields(self))
        )

    @property
    def given(self) -> bool:
        return len(self.missing) < len(fields(self))

    @property
    def missing(self) -> list[str]:
        return [row.name for row in fields(self) if not getattr(self, row.name)]


_TEXTS = frozenset({"image_digest", "source_revision"})
ENVIRONMENT = {
    "promotion_receipt": "CUSTOS_RUNTIME_PROMOTION_RECEIPT",
    "promotion_bundle": "CUSTOS_RUNTIME_PROMOTION_BUNDLE",
    "sigstore_trusted_root": "CUSTOS_RUNTIME_SIGSTORE_TRUSTED_ROOT",
    # Not CUSTOS_RUNTIME_IMAGE_DIGEST: that one says what the runner is, in every mode.
    "image_digest": "CUSTOS_RUNTIME_ADMISSION_IMAGE_DIGEST",
    "source_revision": "CUSTOS_RUNTIME_ADMISSION_SOURCE_REVISION",
    "revocation_list": "CUSTOS_RUNTIME_REVOCATION_LIST",
    "revocation_bundle": "CUSTOS_RUNTIME_REVOCATION_BUNDLE",
}


@dataclass(frozen=True, slots=True)
class AdmissionDecision:
    """Whether live may start here, and what the answer rests on."""

    outcome: Literal["accepted", "refused", "absent"]
    reason_code: str | None
    reason_class: str
    checked_at: datetime
    promotion_receipt_sha256: str | None = None
    promotion_expires_at: datetime | None = None
    revocation_expires_at: datetime | None = None
    revocation_sequence: int | None = None
    candidate_digest: str | None = None
    source_revision: str | None = None
    receipt_a_sha256: str | None = None
    receipt_b_sha256: str | None = None
    contract_digest: str | None = None

    @property
    def accepted(self) -> bool:
        return self.outcome == "accepted"

    def refuse(self, code: str) -> AdmissionDecision:
        return replace(self, outcome="refused", reason_code=code, reason_class=reason_class(code))

    def summary(self) -> str:
        """For a person: ``accepted``, ``absent`` or ``refused(<reason_code>)``."""
        return f"refused({self.reason_code})" if self.outcome == "refused" else self.outcome

    def subject(self) -> dict[str, str] | None:
        """The five identifiers a revocation can name, or None when one is unknown."""
        values = {
            "candidate_digest": self.candidate_digest,
            "source_revision": self.source_revision,
            "receipt_b": self.receipt_b_sha256,
            "receipt_a": self.receipt_a_sha256,
            "promotion_receipt": self.promotion_receipt_sha256,
        }
        return None if None in values.values() else values  # type: ignore[return-value]

    def line(self, stage: Literal["receipts", "binding"]) -> str:
        """The one line for whoever reads the output of this process. No path, no document."""
        body = {
            "stage": stage,
            "outcome": self.outcome,
            "reason_code": self.reason_code,
            "reason_class": self.reason_class,
            "promotion_receipt_sha256": self.promotion_receipt_sha256,
            "candidate_digest": self.candidate_digest,
            "source_revision": self.source_revision,
            "expires_at": utc_text(self.promotion_expires_at),
            "revocation_expires_at": utc_text(self.revocation_expires_at),
            "revocation_sequence": self.revocation_sequence,
            "checked_at": utc_text(self.checked_at),
        }
        return LINE_PREFIX + json.dumps(
            body, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        )


def utc_text(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True, slots=True)
class Admission:
    """A decision with what the rest of the process needs to keep judging."""

    decision: AdmissionDecision
    inputs: AdmissionInputs
    state_file: Path | None = None
    trusted_root: bytes | None = None
    # The highest number on disk, or None when the file could not be read.
    high_water: int | None = None
    reading: Reading = Reading(issue=VERIFIER_ERROR)

    @property
    def listing(self) -> RevocationList | None:
        """The list this evaluation accepted: verified, and not older than one seen before."""
        listing = self.reading.listing
        if listing is None or self.high_water is None or listing.sequence < self.high_water:
            return None
        return listing


def evaluate(
    inputs: AdmissionInputs,
    state_root: Path | None,
    *,
    capability: Path | None = None,
    now: datetime | None = None,
    pause: Callable[[float], None] = time.sleep,
) -> Admission:
    """Judge the inputs. Read-only, and every problem is an answer, never an exception."""
    now = now or datetime.now(UTC)
    # Filled as far as the checks get, so that a refusal still says what it was about.
    known: dict[str, Any] = {}
    evidence: dict[str, Any] = {}
    code: str | None
    try:
        code = _judge(inputs, state_root, now, pause, known, evidence)
    except InputError as error:
        code = error.code
    except Exception as error:  # noqa: BLE001 - live stays closed and the runner goes on
        _log.error("runtime_admission_internal_error", error_type=type(error).__name__)
        code = "admission_internal_error"
    outcome: Any = (
        "accepted" if code is None else "absent" if code == "inputs_absent" else "refused"
    )
    decision = AdmissionDecision(outcome, code, reason_class(code), now, **known)
    if decision.accepted and capability is not None:
        decision = _bound(decision, capability)
    return Admission(decision, inputs, **evidence)


def _judge(
    inputs: AdmissionInputs,
    state_root: Path | None,
    now: datetime,
    pause: Callable[[float], None],
    known: dict[str, Any],
    evidence: dict[str, Any],
) -> str | None:
    if not inputs.given:
        return "inputs_absent"
    if inputs.missing:
        return f"input_missing_{inputs.missing[0]}"
    if state_root is None:
        return "production_state_root_required"
    root = _trusted_root(Path(inputs.sigstore_trusted_root))  # type: ignore[arg-type]
    evidence["trusted_root"] = root
    evidence["state_file"] = state_file = Path(state_root) / STATE_FILE

    # Always read, whatever the receipts come to: a list that was seen once has to count
    # from then on, also when this start is refused for another reason.
    reading = look_at_list(
        Path(inputs.revocation_list),  # type: ignore[arg-type]
        Path(inputs.revocation_bundle),  # type: ignore[arg-type]
        root,
        pause,
    )
    evidence["reading"] = reading
    listing = reading.listing
    if listing is not None:
        known["revocation_sequence"] = listing.sequence
        known["revocation_expires_at"] = listing.expires_at
    try:
        evidence["high_water"] = read_high_water(state_file)
    except InputError:
        evidence["high_water"] = None

    promotion = _promotion(inputs, root, known)
    if listing is None:
        # A list that cannot be judged at all is a fault here, not a statement of the list.
        issue = reading.issue
        return "admission_internal_error" if issue == VERIFIER_ERROR else issue
    if evidence["high_water"] is None:
        return UNREADABLE
    if listing.sequence < evidence["high_water"]:
        return ROLLBACK
    # A revocation does not lapse with the list that carries it.
    if revoked := listing.match(**_subject(known)):
        return revoked
    clocks = [promotion.clock_issue(now), listing.current_issue(now=now, high_water=0)]
    issues = [issue for issue in clocks if issue]
    # Something that does not hold comes before something that has only grown old.
    return next((row for row in issues if reason_class(row) != "aged"), None) or next(
        iter(issues), None
    )


def _subject(known: Mapping[str, Any]) -> dict[str, str]:
    return {
        "candidate_digest": known["candidate_digest"],
        "source_revision": known["source_revision"],
        "receipt_b": known["receipt_b_sha256"],
        "receipt_a": known["receipt_a_sha256"],
        "promotion_receipt": known["promotion_receipt_sha256"],
    }


def _trusted_root(path: Path) -> bytes:
    raw = read_input(path, "trusted_root_unreadable")

    class Repeated(Exception):
        pass

    def members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        try:
            return unique_members(pairs)
        except ValueError as error:
            raise Repeated from error

    try:
        json.loads(raw, object_pairs_hook=members)
        _trusted_root_from_bytes(_load_sigstore_bindings(), raw)
    except Repeated as error:
        raise InputError("trusted_root_duplicate_key") from error
    except Exception as error:
        raise InputError("trusted_root_malformed") from error
    return raw


def _promotion(inputs: AdmissionInputs, root: bytes, known: dict[str, Any]) -> Any:
    """The promotion of exactly this image, running on what it was accepted for."""
    digest, revision = _image_digest(inputs), str(inputs.source_revision)
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise InputError("source_revision_malformed")
    known["candidate_digest"], known["source_revision"] = digest, revision
    if _running_revision() != revision:
        raise InputError("running_revision_mismatch")

    raw = read_input(Path(inputs.promotion_receipt), "input_missing_promotion_receipt")  # type: ignore[arg-type]
    known["promotion_receipt_sha256"] = hashlib.sha256(raw).hexdigest()
    bundle = read_input(Path(inputs.promotion_bundle), "input_missing_promotion_bundle")  # type: ignore[arg-type]
    promotion = read_promotion(raw, bundle, root)
    known["promotion_expires_at"] = promotion.expires_at
    known["receipt_a_sha256"] = promotion.deployed.sha256
    known["receipt_b_sha256"] = promotion.tested.sha256
    bound = promotion.value["candidate"]
    if (bound["digest"], bound["source_revision"]) != (digest, revision):
        raise InputError("candidate_binding_mismatch")
    accepted_for = promotion.tested.value["target_runtime"]
    known["contract_digest"] = accepted_for["capability_contract_digest"]
    try:
        engine = installed_engine_version()
    except RuntimeIdentityError as error:
        raise InputError("engine_version_mismatch") from error
    if engine != accepted_for["engine_version"]:
        raise InputError("engine_version_mismatch")
    if _platform() not in accepted_for["platforms"]:
        raise InputError("platform_not_admitted")
    return promotion


def _image_digest(inputs: AdmissionInputs) -> str:
    digest = str(inputs.image_digest)
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise InputError("image_digest_malformed")
    return digest


def _running_revision() -> str:
    try:
        file = _read_stable_regular_file(RUNTIME_SOURCE_REVISION_FILE, "image source revision")
        return file.decode("ascii").strip()
    except Exception as error:
        raise InputError("running_revision_unavailable") from error


def _platform() -> str | None:
    return _MACHINES.get(platform.machine()) if sys.platform == "linux" else None


def _bound(decision: AdmissionDecision, capability: Path) -> AdmissionDecision:
    """What a start checks later: the published capability declares the admitted image."""
    from custos.core.runner_fact import RunnerCapabilityReceipt

    try:
        manifest = RunnerCapabilityReceipt.load(capability).capability_manifest
        require_declared_runtime(manifest, observe_runtime_identity(os.environ), admission=decision)
    except Exception as error:  # noqa: BLE001 - either way the next start would not be live
        _log.error("runtime_admission_binding_refused", error_type=type(error).__name__)
        code = getattr(error, "code", None)
        return decision.refuse(code if code in NOT_ADMITTED else "runtime_identity_not_admitted")
    return decision


def admit(
    inputs: AdmissionInputs, state_root: Path | None, *, now: datetime | None = None
) -> Admission:
    """The evaluation of a start. It also remembers the number of the list it verified."""
    admission = evaluate(inputs, state_root, now=now)
    listing = admission.listing
    if (
        listing is None
        or admission.state_file is None
        or admission.high_water is None
        or listing.sequence <= admission.high_water
    ):
        return admission
    try:
        write_high_water(admission.state_file, listing.sequence)
    except OSError as error:
        # The regular check tries again, and reports it once there is somewhere to report to.
        _log.error("revocation_state_write_failed", error_type=type(error).__name__)
        return admission
    return replace(admission, high_water=listing.sequence)


def preflight(
    inputs: AdmissionInputs,
    state_root: Path | None,
    capability: Path,
    *,
    margin: timedelta = PREFLIGHT_MARGIN,
    now: datetime | None = None,
    pause: Callable[[float], None] = time.sleep,
) -> AdmissionDecision:
    """What a restart right now would decide, with time to spare.

    Run it in the same container, because the answer depends on the image, the environment
    and the mounts. A refused restart of a running live deployment is final, so ask here
    first. Nothing is written.
    """
    now = now or datetime.now(UTC)
    decision = evaluate(inputs, state_root, capability=capability, now=now, pause=pause).decision
    if not decision.accepted:
        return decision
    for code, expires_at in (
        ("promotion_receipt_expiring", decision.promotion_expires_at),
        ("revocation_list_expiring", decision.revocation_expires_at),
    ):
        if expires_at is None or expires_at - now <= margin:
            return decision.refuse(code)
    return decision


@dataclass(frozen=True, slots=True)
class ListCheck:
    """What a host has to know about a revocation list before it replaces the mounted one."""

    outcome: Literal["usable", "revoked", "unusable"]
    reason_code: str | None
    checked_at: datetime
    listing: RevocationList | None = None
    high_water: int | None = None
    # What the entries were compared with: up to five identifiers, in the order of the reasons.
    subject: Mapping[str, str] = field(default_factory=dict)
    # Why the receipts could not be compared. The list itself is judged all the same.
    promotion_issue: str | None = None

    def report(self) -> dict[str, Any]:
        """The members of the start's own line, where both have one. No path, no document."""
        listing = self.listing
        return {
            "schema_version": 1,
            "check": "revocation_list",
            "outcome": self.outcome,
            "reason_code": self.reason_code,
            "reason_class": reason_class(self.reason_code),
            "revocation_sequence": listing.sequence if listing else None,
            "revocation_issued_at": utc_text(listing.issued_at if listing else None),
            "revocation_expires_at": utc_text(listing.expires_at if listing else None),
            "highest_seen_sequence": self.high_water,
            "candidate_digest": self.subject.get("candidate_digest"),
            "source_revision": self.subject.get("source_revision"),
            "checked_against": list(self.subject),
            "promotion_issue": self.promotion_issue,
            "checked_at": utc_text(self.checked_at),
        }


def check_revocation_list(
    inputs: AdmissionInputs,
    state_root: Path,
    *,
    now: datetime | None = None,
    pause: Callable[[float], None] = time.sleep,
) -> ListCheck:
    """Judge a list as the runner of this image would, before it is put in place.

    Nothing is written, so the number of the list counts only once a runner has read it. The
    two promotion files are optional: without them the receipts cannot be compared.
    """
    now = now or datetime.now(UTC)
    found: dict[str, Any] = {}
    try:
        outcome, code = _judge_list(inputs, Path(state_root), now, pause, found)
    except InputError as error:
        outcome, code = "unusable", error.code
    except Exception as error:  # noqa: BLE001 - the host has to get an answer, and keep its list
        _log.error("revocation_list_check_failed", error_type=type(error).__name__)
        outcome, code = "unusable", "admission_internal_error"
    return ListCheck(outcome, code, now, **found)


def _judge_list(
    inputs: AdmissionInputs,
    state_root: Path,
    now: datetime,
    pause: Callable[[float], None],
    found: dict[str, Any],
) -> tuple[Any, str | None]:
    needed = ("sigstore_trusted_root", "image_digest", "revocation_list", "revocation_bundle")
    for name in needed:
        if name in inputs.missing:
            raise InputError(f"input_missing_{name}")
    subject = {
        "candidate_digest": _image_digest(inputs),
        "source_revision": _running_revision(),
    }
    found["subject"] = subject
    root = _trusted_root(Path(inputs.sigstore_trusted_root))  # type: ignore[arg-type]
    reading = look_at_list(
        Path(inputs.revocation_list),  # type: ignore[arg-type]
        Path(inputs.revocation_bundle),  # type: ignore[arg-type]
        root,
        pause,
    )
    if reading.listing is None:
        issue = reading.issue
        raise InputError("admission_internal_error" if issue == VERIFIER_ERROR else str(issue))
    listing = found["listing"] = reading.listing
    # A runner makes its state root at the first start. Here a missing one is a wrong mount.
    if not state_root.is_dir():
        raise InputError(UNREADABLE)
    high_water = found["high_water"] = read_high_water(state_root / STATE_FILE)
    if listing.sequence < high_water:
        raise InputError(ROLLBACK)
    try:
        found["subject"] = subject | _receipts(inputs, root, subject["source_revision"])
    except InputError as error:
        found["promotion_issue"] = error.code
    except Exception as error:  # noqa: BLE001 - a fault of the receipts is none of the list
        _log.error("revocation_list_receipts_unreadable", error_type=type(error).__name__)
        found["promotion_issue"] = "admission_internal_error"
    # As at a start: a revocation comes first, also when the list has expired.
    for kind, value in found["subject"].items():
        if (kind, value) in listing.entries:
            return "revoked", f"revoked_{kind}"
    issue = listing.current_issue(now=now, high_water=high_water)
    return ("unusable", issue) if issue else ("usable", None)


def _receipts(inputs: AdmissionInputs, root: bytes, revision: str) -> dict[str, str]:
    """The three receipts of this image's promotion, or none when no promotion was given."""
    given = [name for name in ("promotion_receipt", "promotion_bundle") if getattr(inputs, name)]
    if not given:
        return {}
    if len(given) == 1:
        (missing,) = {"promotion_receipt", "promotion_bundle"} - set(given)
        raise InputError(f"input_missing_{missing}")
    known: dict[str, Any] = {}
    _promotion(replace(inputs, source_revision=revision), root, known)
    subject = _subject(known)
    return {kind: subject[kind] for kind in RECEIPT_KINDS}
