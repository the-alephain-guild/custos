"""Ask whether a restart of this runner would be admitted for live, before restarting it.

``arx-runner restart check`` runs in the runner's own container, because the answer depends on
its image, its environment and its mounts. It evaluates them as the next start would, and
wants a day to spare on both documents that expire: a start of a running live deployment that
is refused is final. It writes nothing, reads no key and reaches no network.

The output is one JSON line; diagnostics go to standard error. The exit code says what to do:

- 0, ``usable``: a restart would be admitted.
- 3, ``revoked``: the mounted list names this image. Do not restart, and call a person.
- 4, ``unusable``: do not restart, and see to the reason first.
- Anything else is a failure of the call itself. Treat it as 4.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from custos.core.runtime_admission import (
    ENVIRONMENT,
    AdmissionDecision,
    AdmissionInputs,
    preflight,
    utc_text,
)

EXIT_CODES = {"usable": 0, "revoked": 3, "unusable": 4}


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "restart", help="Ask whether a restart of this runner would be admitted for live."
    )
    actions = parser.add_subparsers(dest="restart_action", required=True)
    summary = (
        "Run in the runner's container: evaluate what is mounted as the next start would, with "
        "a day to spare. Exit 0 is usable, 3 names this image, 4 is not usable."
    )
    check = actions.add_parser("check", help=summary, description=summary)
    check.add_argument("--production-state-root", required=True, type=Path)
    check.add_argument(
        "--runner-capability",
        type=Path,
        help="Default: runner-capability.json in the production state root.",
    )
    for name, variable in ENVIRONMENT.items():
        kind = str if name in {"image_digest", "source_revision"} else Path
        check.add_argument(
            f"--runtime-{name.replace('_', '-')}",
            dest=name,
            type=kind,
            help=f"Default: the value of {variable}.",
        )
    check.set_defaults(handler=_check)


def _check(args: argparse.Namespace) -> int:
    given = AdmissionInputs(**{name: getattr(args, name) for name in ENVIRONMENT})
    inputs = given.over(AdmissionInputs.from_environment(os.environ))
    capability = args.runner_capability or args.production_state_root / "runner-capability.json"
    now = datetime.now(UTC)
    # The runner's log goes to standard output, which here belongs to the one line.
    with contextlib.redirect_stdout(sys.stderr):
        decision = preflight(inputs, args.production_state_root, capability, now=now)
    outcome = _outcome(decision)
    report = {
        "schema_version": 1,
        "check": "restart",
        "outcome": outcome,
        "reason_code": decision.reason_code,
        "reason_class": decision.reason_class,
        "candidate_digest": decision.candidate_digest,
        "source_revision": decision.source_revision,
        "promotion_expires_at": utc_text(decision.promotion_expires_at),
        "revocation_sequence": decision.revocation_sequence,
        "revocation_expires_at": utc_text(decision.revocation_expires_at),
        "checked_at": utc_text(now),
    }
    print(json.dumps(report, sort_keys=True, separators=(",", ":")))
    return EXIT_CODES[outcome]


def _outcome(decision: AdmissionDecision) -> str:
    if decision.accepted:
        return "usable"
    return "revoked" if str(decision.reason_code).startswith("revoked_") else "unusable"


__all__ = ["EXIT_CODES", "register"]
