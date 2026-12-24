"""Check a runtime revocation list before the host puts it in place of the mounted one.

``arx-runner revocation-list check`` runs inside the runner's own image and judges the list
with the code a start uses: the signature, who signed it and on what kind of machine, its
number against the highest one this runner has seen, its age, and whether it names this
image. It reads only the files it is given and the image it runs in. It writes nothing, so
the state root can be mounted read-only, and it reads no key and reaches no network.

The output is one JSON line; diagnostics go to standard error. The exit code says what to do:

- 0, ``usable``: put the list in place.
- 3, ``revoked``: the list is genuine and names this image. Put it in place, so that the
  runner sees it, and call a person.
- 4, ``unusable``: keep the list that is mounted, and report the reason.
- Anything else is a failure of the call itself. Treat it as 4.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
from pathlib import Path

from custos.core.runtime_admission import ENVIRONMENT, AdmissionInputs, check_revocation_list

EXIT_CODES = {"usable": 0, "revoked": 3, "unusable": 4}


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "revocation-list",
        help="Check a runtime revocation list before it is put in place.",
    )
    actions = parser.add_subparsers(dest="revocation_list_action", required=True)
    check = actions.add_parser(
        "check",
        help=(
            "Run in the runner's image: judge a signed revocation list as a start would. "
            "Exit 0 is usable, 3 names this image, 4 is not usable."
        ),
    )
    check.add_argument("--list", required=True, type=Path, dest="revocation_list")
    check.add_argument("--bundle", required=True, type=Path, dest="revocation_bundle")
    check.add_argument("--production-state-root", required=True, type=Path)
    for option, name, kind in (
        ("--trusted-root", "sigstore_trusted_root", Path),
        ("--image-digest", "image_digest", str),
        ("--promotion-receipt", "promotion_receipt", Path),
        ("--promotion-bundle", "promotion_bundle", Path),
    ):
        check.add_argument(
            option, dest=name, type=kind, help=f"Default: the value of {ENVIRONMENT[name]}."
        )
    check.set_defaults(handler=_check)


def _check(args: argparse.Namespace) -> int:
    given = AdmissionInputs(
        promotion_receipt=args.promotion_receipt,
        promotion_bundle=args.promotion_bundle,
        sigstore_trusted_root=args.sigstore_trusted_root,
        image_digest=args.image_digest,
        revocation_list=args.revocation_list,
        revocation_bundle=args.revocation_bundle,
    )
    inputs = given.over(AdmissionInputs.from_environment(os.environ))
    # The runner's log goes to standard output, which here belongs to the one line.
    with contextlib.redirect_stdout(sys.stderr):
        result = check_revocation_list(inputs, args.production_state_root)
    print(json.dumps(result.report(), sort_keys=True, separators=(",", ":")))
    return EXIT_CODES[result.outcome]


__all__ = ["EXIT_CODES", "register"]
