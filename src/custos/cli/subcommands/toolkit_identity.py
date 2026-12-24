"""Check, before a live runner upgrade, that every live strategy fits the target image.

``arx-runner toolkit-identity check`` runs inside the target runner image, with
each live instance's release material mounted read-only. For every instance it
verifies the release BOM against its digest and runs the same judgement live
applies before it activates an artifact, so an instance it reports as consistent
passes that toolkit and engine check on the upgraded runner. Whether it then
starts depends on the other gates as well, which this check does not evaluate.
It also asks what a start of this image would decide about live: the runtime
promotion receipt with its signatures, and the current revocation list.

It reads only the files it is given and the image it runs in: it does not reach a
venue, read a credential or write any state.

Each ``--material`` file is a JSON object with ``deployment_instance_id``,
``release_bom_canonical_json`` and ``release_bom_digest``, the fields of the
runner's release material of that instance. It may also carry
``testnet_qualification`` with the ``runtime_image_digest`` and ``engine_version``
the instance's live promotion qualified on; the check then says whether those
equal the target. That is a hint only: an instance already running is not
promoted again on restart, but a strategy republished for the new image is.

The output is one JSON line per instance and a last line with the overall result;
diagnostics, such as why the image identity is untrusted, go to standard error.
Exit 0 means every instance is consistent and the image is admitted; 1 means some
instance needs handling or the image is not admitted; 2 means the input is unusable.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from custos.core.runner_material_authority import (
    RunnerMaterialResolutionError,
    _verified_canonical_document,
)
from custos.core.runtime_admission import AdmissionDecision, AdmissionInputs, evaluate
from custos.core.toolkit_identity import (
    BuildToolkitIdentity,
    RuntimeToolkitIdentity,
    build_identity_from_release_bom,
    judge,
    observe_runtime_toolkit_identity,
)


class MaterialError(ValueError):
    """A material file cannot be read at all, so no instance can be named."""


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "toolkit-identity",
        help="Check live release material against this runner image's toolkit and engine.",
    )
    actions = parser.add_subparsers(dest="toolkit_identity_action", required=True)
    check = actions.add_parser(
        "check",
        help=(
            "Before a live runner upgrade, run in the target image: judge every live "
            "instance's release BOM against the image and require the image's runtime "
            "promotion receipt."
        ),
    )
    check.add_argument("--material", required=True, action="append", type=Path)
    check.add_argument("--runtime-image-digest", required=True)
    check.add_argument("--runtime-source-revision", required=True)
    check.add_argument("--runtime-promotion-receipt", required=True, type=Path)
    check.add_argument("--runtime-promotion-bundle", required=True, type=Path)
    check.add_argument("--runtime-sigstore-trusted-root", required=True, type=Path)
    check.add_argument("--runtime-revocation-list", required=True, type=Path)
    check.add_argument("--runtime-revocation-bundle", required=True, type=Path)
    check.add_argument("--production-state-root", required=True, type=Path)
    check.set_defaults(handler=_check)


def _report_to_stderr(event: str, fields: dict[str, object]) -> None:
    print(json.dumps({"diagnostic": event, **fields}, sort_keys=True), file=sys.stderr)


def _read_material(path: Path) -> dict[str, Any]:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise MaterialError(f"{path}: {type(error).__name__}") from error
    if not isinstance(document, dict):
        raise MaterialError(f"{path}: material must be a JSON object")
    instance = document.get("deployment_instance_id")
    if not isinstance(instance, str) or not instance:
        raise MaterialError(f"{path}: material names no deployment_instance_id")
    return document


def _build_identity(material: dict[str, Any]) -> BuildToolkitIdentity:
    try:
        bom = _verified_canonical_document(
            material,
            bytes_field="release_bom_canonical_json",
            digest_field="release_bom_digest",
            label="release BOM",
        )
    except RunnerMaterialResolutionError as error:
        return BuildToolkitIdentity("release", unreadable=str(error))
    return build_identity_from_release_bom(bom)


def _equal_or_unknown(value: object, target: object) -> bool | None:
    return None if value is None else value == target


def check_instance(
    material: dict[str, Any],
    runtime: RuntimeToolkitIdentity,
    target_image_digest: str,
) -> dict[str, Any]:
    """One instance's line: the judgement, and whether its qualification is the target's."""

    consistency = judge(_build_identity(material), runtime)
    qualification = material.get("testnet_qualification")
    if not isinstance(qualification, dict):
        qualification = {}
    summary = consistency.summary()
    return {
        "deployment_instance_id": material["deployment_instance_id"],
        "state": summary["state"],
        "mismatches": summary["mismatches"],
        "refusal_reason": consistency.refusal_reason(),
        "build_toolkit_manifest": summary["build_toolkit_manifest"],
        "build_engine_version": summary["build_engine_version"],
        "runtime_candidate_version": summary["runtime_candidate_version"],
        "runtime_engine_version": summary["runtime_engine_version"],
        "qualification_image_is_target": _equal_or_unknown(
            qualification.get("runtime_image_digest"), target_image_digest
        ),
        "qualification_engine_is_target": _equal_or_unknown(
            qualification.get("engine_version"), runtime.engine_version
        ),
    }


def _admission(args: Any) -> AdmissionDecision:
    inputs = AdmissionInputs(
        promotion_receipt=args.runtime_promotion_receipt,
        promotion_bundle=args.runtime_promotion_bundle,
        sigstore_trusted_root=args.runtime_sigstore_trusted_root,
        image_digest=args.runtime_image_digest,
        source_revision=args.runtime_source_revision,
        revocation_list=args.runtime_revocation_list,
        revocation_bundle=args.runtime_revocation_bundle,
    )
    return evaluate(inputs, args.production_state_root).decision


def run_check(
    material_paths: Sequence[Path],
    admission_args: object,
    *,
    runtime: Callable[[], RuntimeToolkitIdentity] | None = None,
    load_admission: Callable[[object], AdmissionDecision] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Judge every material against this image and check the image's admission."""

    runtime = runtime or (lambda: observe_runtime_toolkit_identity(report=_report_to_stderr))
    load_admission = load_admission or _admission
    materials = [_read_material(path) for path in material_paths]
    target_image_digest = str(getattr(admission_args, "runtime_image_digest", ""))
    admission = load_admission(admission_args)
    admitted = admission.accepted and admission.candidate_digest == target_image_digest
    observed = runtime()
    lines = [check_instance(material, observed, target_image_digest) for material in materials]
    not_consistent = [
        line["deployment_instance_id"] for line in lines if line["state"] != "consistent"
    ]
    overall = {
        "overall": "pass" if admitted and not not_consistent else "fail",
        "instances": len(lines),
        "not_consistent": not_consistent,
        "image_admitted": admitted,
        "admission_error": admission.reason_code,
        "target_image_digest": target_image_digest,
        "runtime_candidate_version": observed.candidate_version if observed.trusted else None,
        "runtime_engine_version": observed.engine_version,
    }
    return lines, overall


def _check(args: argparse.Namespace) -> int:
    try:
        lines, overall = run_check(args.material, args)
    except MaterialError as error:
        print(f"toolkit-identity check: {error}", file=sys.stderr)
        return 2
    for line in [*lines, overall]:
        print(json.dumps(line, sort_keys=True))
    return 0 if overall["overall"] == "pass" else 1


__all__ = ["MaterialError", "check_instance", "register", "run_check"]
