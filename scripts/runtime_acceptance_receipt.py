#!/usr/bin/env python3
"""Write the runtime's self-acceptance from what the acceptance run left behind.

`write` makes the receipt, `check` reads it back with its signature.

There is no option to state a result. The commands in the receipt come from the
result files, the platforms from what was hashed, and the runtime from what the
candidate declared; each has to agree with the reviewed declaration. A result that is
missing, incomplete or failed ends here without a receipt.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from acceptance.runtime import results
from acceptance.runtime.matrix import DEFERRED
from custos.contracts.runtime_admission_inputs import InputError, parse_declaration, utc_time
from custos.contracts.runtime_candidate_receipts import (
    GITHUB_ISSUER,
    MAIN,
    SELF,
    VALIDITY,
    parse_acceptance,
)
from scripts.runtime_signature import production_trusted_root, signer_of

RECEIPT_ID = "CUSTOS-RUNTIME-CANDIDATE-SELF-ACCEPTANCE-V2"


class ReceiptRefused(ValueError):
    """The evidence does not support a receipt for this candidate."""


def _require(condition: object, message: str) -> None:
    if not condition:
        raise ReceiptRefused(message)


def _asset(path: str, raw: bytes) -> dict[str, Any]:
    return {"path": path, "sha256": hashlib.sha256(raw).hexdigest(), "size_bytes": len(raw)}


def _check_result(
    result: Mapping[str, Any], declared: Mapping[str, Any], observed: Mapping[str, Any]
) -> str:
    """Refuse a result of another run, candidate, fixture set or runtime."""
    results.require_complete(result)
    bound, target = declared["candidate"], declared["target_runtime"]
    candidate = result["candidate"]
    platform = str(candidate["platform"])
    _require(
        platform in {row["platform"] for row in observed["platforms"]},
        f"{platform} was tested but not observed",
    )
    expected = {
        "acceptance run": (result["acceptance_run_id"], declared["acceptance_run_id"]),
        "index digest": (candidate["index_digest"], bound["digest"]),
        "source revision": (candidate["source_revision"], bound["source_revision"]),
        "image": (candidate["image"], f"{bound['repository']}@{bound['digest']}"),
        "fixture set": (result["fixture_set"]["digest"], declared["fixture_set"]["digest"]),
        # A set made for development stays unusable here, whoever signed it.
        "fixture profile": (result["fixture_set"]["profile"], "published"),
        "capability contract": (
            result["declared"]["capability_contract_digest"],
            target["capability_contract_digest"],
        ),
        "declared runtime": (
            result["declared"]["runtime"],
            {
                "distribution": "oci_image",
                "image_digest": bound["digest"],
                "source_revision": bound["source_revision"],
                "engine": target["engine"],
                "engine_version": target["engine_version"],
            },
        ),
    }
    for name, (found, wanted) in expected.items():
        _require(found == wanted, f"{platform}: the {name} is {found!r}, expected {wanted!r}")
    return platform


def build(
    *,
    declaration: bytes,
    observation: bytes,
    result_files: Sequence[bytes],
    approval: bytes,
    revision: str,
    run_id: str,
    run_attempt: int,
    now: datetime,
) -> bytes:
    """The receipt's exact bytes, or the reason why there is none."""
    declared = parse_declaration(declaration)
    observed = json.loads(observation)
    by_platform: dict[str, tuple[dict[str, Any], bytes]] = {}
    for raw in result_files:
        result = results.parse(raw)
        platform = _check_result(result, declared, observed)
        _require(platform not in by_platform, f"{platform} has two results")
        by_platform[platform] = (result, raw)
    # A platform may be tested without being claimed, never the other way round.
    wanted = set(declared["target_runtime"]["platforms"])
    _require(
        wanted <= set(by_platform),
        f"tested {sorted(by_platform)}, the declaration needs {sorted(wanted)}",
    )

    receipts = [_asset("observed.json", observation)]
    commands = []
    for platform, (result, raw) in sorted(by_platform.items()):
        name = f"result-{platform.replace('/', '-')}.json"
        receipts.append(_asset(name, raw))
        commands.append(
            {
                "command": shlex.join(
                    ["python3", "-m", "acceptance.runtime", "--image", result["candidate"]["image"],
                     "--fixture-digest", result["fixture_set"]["digest"], "--output", name]
                ),
                "exit_code": 0,
                "started_at": result["started_at"],
                "finished_at": result["finished_at"],
                "output_sha256": hashlib.sha256(raw).hexdigest(),
            }
        )  # fmt: skip
    accepted = now.astimezone(UTC).replace(microsecond=0)
    _require(
        all(utc_time(row["finished_at"]) <= accepted for row in commands),
        "a scenario run ends after the receipt",
    )

    def stamp(value: datetime) -> str:
        return value.strftime("%Y-%m-%dT%H:%M:%SZ")

    document = {
        "schema_version": 2,
        "receipt_id": RECEIPT_ID,
        "owner": "custos",
        "acceptance_scope": "runtime-self-acceptance",
        "status": "ACCEPTED",
        "issuer": {
            "profile": "github_oidc",
            "role": SELF.name,
            "repository": SELF.repository,
            "revision": revision,
            "source_ref": MAIN,
            "run_id": run_id,
            "run_attempt": run_attempt,
            "runner_environment": "github_hosted",
            "oidc_issuer": GITHUB_ISSUER,
            "workflow_file": SELF.workflow,
            "workflow_identity": SELF.workflow_identity,
            "trigger": "workflow_dispatch",
            "environment": SELF.environment,
        },
        "approval": json.loads(approval),
        "evidence": {"commands": commands, "receipts": receipts},
        "accepted_at": stamp(accepted),
        "expires_at": stamp(accepted + VALIDITY),
        "candidate": declared["candidate"],
        "observed": observed,
        "target_runtime": declared["target_runtime"],
        "acceptance_run_id": declared["acceptance_run_id"],
        "fixture_set_digest": declared["fixture_set"]["digest"],
        "invariants": {
            "exact_digest_reverified": True,
            "layers_rehashed": True,
            "rebuild_permitted": False,
            "retag_substitute_permitted": False,
        },
        "deferred_to_gate": list(DEFERRED),
    }
    raw = json.dumps(document, indent=2, sort_keys=True).encode() + b"\n"
    parse_acceptance(raw, "receipt_b")
    return raw


def _run_identity(environ: Mapping[str, str]) -> dict[str, Any]:
    """The run that is signing, as GitHub describes it to the job."""
    fixed = {
        "GITHUB_REPOSITORY": SELF.repository,
        "GITHUB_REF": MAIN,
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_WORKFLOW_REF": f"{SELF.repository}/{SELF.workflow}@{MAIN}",
        "RUNNER_ENVIRONMENT": "github-hosted",
    }
    for name, value in fixed.items():
        _require(environ.get(name) == value, f"{name} is not {value}")
    _require(re.fullmatch("[0-9a-f]{40}", environ.get("GITHUB_SHA", "")), "GITHUB_SHA is missing")
    return {
        "revision": environ["GITHUB_SHA"],
        "run_id": environ["GITHUB_RUN_ID"],
        "run_attempt": int(environ["GITHUB_RUN_ATTEMPT"]),
    }


def check(receipt: bytes, bundle: bytes, trusted_root: bytes, *, revision: str) -> None:
    """Refuse a signed receipt that this run did not make for this commit."""
    accepted = parse_acceptance(receipt, "receipt_b")
    signer = signer_of(receipt, bundle, trusted_root)
    expected = {
        "issuer": GITHUB_ISSUER,
        "identity": SELF.workflow_identity,
        "repository": SELF.repository,
        "revision": revision,
        "source_ref": MAIN,
        "trigger": "workflow_dispatch",
        "runner_environment": "github-hosted",
    }
    for name, wanted in expected.items():
        found = getattr(signer, name)
        _require(found == wanted, f"the signer's {name} is {found}, expected {wanted}")
    _require(accepted.value["issuer"]["revision"] == revision, "the receipt names another commit")


def _write(args: argparse.Namespace) -> bytes:
    receipt = build(
        declaration=args.declaration.read_bytes(),
        observation=args.observed.read_bytes(),
        result_files=[path.read_bytes() for path in args.result],
        approval=args.approval.read_bytes(),
        now=datetime.now(UTC),
        **_run_identity(os.environ),
    )
    with args.receipt.open("xb") as output:
        output.write(receipt)
    return receipt


def _check(args: argparse.Namespace) -> bytes:
    receipt: bytes = args.receipt.read_bytes()
    revision = _run_identity(os.environ)["revision"]
    check(receipt, args.bundle.read_bytes(), production_trusted_root(), revision=revision)
    return receipt


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    write = commands.add_parser("write")
    write.set_defaults(run=_write)
    write.add_argument("--declaration", type=Path, required=True)
    write.add_argument("--observed", type=Path, required=True)
    write.add_argument("--result", type=Path, action="append", required=True)
    write.add_argument("--approval", type=Path, required=True)
    write.add_argument("--receipt", type=Path, required=True)
    signed = commands.add_parser("check")
    signed.set_defaults(run=_check)
    signed.add_argument("--receipt", type=Path, required=True)
    signed.add_argument("--bundle", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        receipt = args.run(args)
    except InputError as error:
        print(f"no receipt: the document is refused as {error.code}", file=sys.stderr)
        return 2
    except (KeyError, OSError, TypeError, ValueError) as error:
        print(f"no receipt: {error}", file=sys.stderr)
        return 2
    print(f"receipt sha256={hashlib.sha256(receipt).hexdigest()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
