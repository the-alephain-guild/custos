#!/usr/bin/env python3
"""Check a selected source commit against freshly fetched origin/main.

Callers must fetch main and, for a tag build, that exact tag before each check.
Exit 2 denies a source, 3 requires full history, and 4 means Git could not decide.
A successful check is local to this checkout and does not issue a receipt.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

MAIN = "refs/remotes/origin/main"
RELEASE_TAG = re.compile(r"refs/tags/v[0-9]+\.[0-9]+\.[0-9]+")
COMMIT = re.compile("[0-9a-f]{40}")


class HistoryUnavailable(Exception):
    """The checkout does not contain everything needed for this comparison."""


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(Path.cwd()), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _commit(ref: str) -> str:
    result = _git("rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
    revision = result.stdout.strip()
    if result.returncode or not COMMIT.fullmatch(revision):
        raise HistoryUnavailable(f"cannot resolve {ref} to a commit")
    return revision


def check(revision: str, ref: str, *, check_head: bool) -> int:
    shallow = _git("rev-parse", "--is-shallow-repository")
    if shallow.returncode:
        raise HistoryUnavailable("cannot inspect the repository")
    if shallow.stdout.strip() == "true":
        print("shallow checkout: use fetch-depth: 0", file=sys.stderr)
        return 3
    if shallow.stdout.strip() != "false":
        raise HistoryUnavailable("unknown repository depth")
    if not COMMIT.fullmatch(revision):
        print("expected a full source commit ID", file=sys.stderr)
        return 2
    if ref != "refs/heads/main" and not RELEASE_TAG.fullmatch(ref):
        print("expected main or a stable release tag", file=sys.stderr)
        return 2

    main_tip = _commit(MAIN)
    result = _git("merge-base", "--is-ancestor", revision, main_tip)
    if result.returncode == 1:
        print("source is not an ancestor of origin/main", file=sys.stderr)
        return 2
    if result.returncode != 0:
        raise HistoryUnavailable(f"git merge-base exited {result.returncode}")
    if _commit(revision) != revision:
        print("source must be a commit, not a tag object", file=sys.stderr)
        return 2
    if ref != "refs/heads/main" and _commit(ref) != revision:
        print("release tag no longer selects the source commit", file=sys.stderr)
        return 2
    if check_head and _commit("HEAD") != revision:
        print("release checkout differs from the source commit", file=sys.stderr)
        return 2
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-revision", required=True)
    parser.add_argument("--source-ref", required=True)
    parser.add_argument(
        "--check-head", action="store_true", help="also verify the release checkout"
    )
    args = parser.parse_args()
    try:
        return check(args.source_revision, args.source_ref, check_head=args.check_head)
    except (HistoryUnavailable, OSError) as error:
        print(f"cannot determine main ancestry: {error}", file=sys.stderr)
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
