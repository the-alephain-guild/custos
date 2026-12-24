#!/usr/bin/env python3
"""Record who approved this protected run, and refuse one that the policy does not allow.

Run it inside the job that the environment protects. GitHub has then already waited for
the approval; this reads it back, compares it with the approval policy on main and writes
the ``approval`` member of a runtime receipt.

The policy only grows. A stricter version counts from the commit that brings it to main. A
looser one has to be announced: it may not start before the cooling period of the version
in force has passed. Times come from the history of main, not from the policy file.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.request import Request, urlopen

from custos.contracts.runtime_admission_inputs import (
    UTC_TIME,
    InputError,
    closed,
    parse_document,
    utc_time,
)

CUSTOS = "the-alephain-guild/custos"
POLICY = Path("docs/authority/runtime-acceptance/approval-policy.json")
ENVIRONMENTS = ("v1-team-runtime-self-acceptance", "v1-team-runtime-promotion")
POLICY_SCHEMA = closed(
    schema_version={"const": 1},
    versions={
        "type": "array",
        "minItems": 1,
        "items": closed(
            approval_mode={"enum": ["separate", "self"]},
            cooling_period_hours={"type": "integer", "minimum": 0, "maximum": 8760},
            effective_at=UTC_TIME,
        ),
    },
)
Fetch = Callable[[str], Any]


class ApprovalRefused(ValueError):
    """The run was not approved in the way the policy asks for, or that cannot be shown."""


@dataclass(frozen=True, slots=True)
class Version:
    mode: str
    cooling: timedelta
    starts: datetime

    def looser_than(self, other: Version) -> bool:
        return self.cooling < other.cooling or (self.mode, other.mode) == ("self", "separate")


def git(*args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(Path.cwd()), *args], capture_output=True, text=True, check=False
    )
    if result.returncode:
        raise ApprovalRefused(f"git {args[0]} failed: {result.stderr.strip()}")
    return result.stdout


def commits_on_main(path: Path) -> list[str]:
    """The commits of main that changed this file, oldest first.

    The first parent is followed, so a pull request counts as its merge. Its own commits
    carry times and authors that its author chose.
    """
    if git("rev-parse", "--is-shallow-repository").strip() != "false":
        raise ApprovalRefused("shallow checkout: use fetch-depth: 0")
    found = git("log", "--first-parent", "--reverse", "--format=%H", "HEAD", "--", str(path))
    return found.split()


def _arrived(commit: str) -> datetime:
    """When a commit reached main: no earlier than anything main already held."""
    times = git("log", "--first-parent", "--format=%ct", commit).split()
    return datetime.fromtimestamp(max(map(int, times)), UTC)


def _in_force(versions: list[Version], at: datetime) -> Version | None:
    return next((version for version in reversed(versions) if version.starts <= at), None)


def policy_in_force(now: datetime) -> tuple[str, str]:
    """The approval mode that holds now, and the digest of the policy file."""
    raw = b""
    seen: list[dict[str, Any]] = []
    versions: list[Version] = []
    for commit in commits_on_main(POLICY):
        raw = git("show", f"{commit}:{POLICY}").encode()
        rows = parse_document(raw, POLICY_SCHEMA)["versions"]
        if rows[: len(seen)] != seen:
            raise ApprovalRefused("the approval policy may only grow")
        arrived = _arrived(commit)
        for row in rows[len(seen) :]:
            version = Version(
                row["approval_mode"], timedelta(hours=row["cooling_period_hours"]), arrived
            )
            stated = utc_time(row["effective_at"])
            before = _in_force(versions, arrived)
            if before and version.looser_than(before):
                if stated < arrived + before.cooling:
                    raise ApprovalRefused("a looser approval policy starts before its cooling ends")
                version = Version(version.mode, version.cooling, stated)
            versions.append(version)
        seen = rows
    if not raw or (Path.cwd() / POLICY).read_bytes() != raw:
        raise ApprovalRefused("the approval policy differs from the one on main")
    held = _in_force(versions, now)
    if held is None:
        raise ApprovalRefused("no approval policy is in force")
    return held.mode, hashlib.sha256(raw).hexdigest()


def _require_two_people(setting: dict[str, Any]) -> None:
    accounts = {
        row["reviewer"]["login"]
        for rule in setting["protection_rules"]
        if rule["type"] == "required_reviewers" and rule["prevent_self_review"] is True
        for row in rule["reviewers"]
        if row["type"] == "User"
    }
    if len(accounts) < 2:
        raise ApprovalRefused("the environment does not ask for a second person")


def _input_authors(fetch: Fetch, declaration: Path) -> set[str]:
    """Who proposed the declaration that this run is about."""
    changes = commits_on_main(declaration)
    pulls = [pull for commit in changes for pull in fetch(f"commits/{commit}/pulls")]
    if not changes or not pulls:
        raise ApprovalRefused("the candidate declaration came without a pull request")
    return {pull["user"]["login"] for pull in pulls}


def record(
    *,
    environment: str,
    declaration: Path,
    run_id: str,
    triggering_actor: str,
    actor: str,
    now: datetime,
    fetch: Fetch,
) -> dict[str, Any]:
    if environment not in ENVIRONMENTS or not re.fullmatch("[1-9][0-9]*", run_id):
        raise ApprovalRefused("unknown environment or run")
    mode, policy_sha256 = policy_in_force(now)
    try:
        reviews = [
            review
            for review in fetch(f"actions/runs/{run_id}/approvals")
            if environment in [row["name"] for row in review["environments"]]
        ]
        approvers = {row["user"]["login"] for row in reviews if row["state"] == "approved"}
        if not approvers:
            raise ApprovalRefused("nobody approved this run")
        if mode == "separate":
            _require_two_people(fetch(f"environments/{environment}"))
            own = {triggering_actor, actor, *_input_authors(fetch, declaration)}
            if {name.casefold() for name in own} & {name.casefold() for name in approvers}:
                raise ApprovalRefused("the approver started this run or proposed its input")
    except (KeyError, TypeError, ValueError) as error:
        if isinstance(error, ApprovalRefused):
            raise
        raise ApprovalRefused("GitHub answered in an unknown form") from error
    return {
        "mode": mode,
        "mechanism": "environment_review",
        "policy_sha256": policy_sha256,
        "triggering_actor": triggering_actor,
        "approvers": sorted(approvers),
        "same_person": triggering_actor in approvers,
        # GitHub does not say when somebody approved. This is when the protected job, which
        # cannot start earlier, read the approval back.
        "approved_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def github(token: str) -> Fetch:
    def fetch(path: str) -> Any:
        request = Request(
            f"https://api.github.com/repos/{CUSTOS}/{path}",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        try:
            with urlopen(request, timeout=30) as response:
                return json.load(response)
        except (URLError, OSError, ValueError) as error:
            raise ApprovalRefused(f"GitHub could not be read: {path}: {error}") from error

    return fetch


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--environment", choices=ENVIRONMENTS, required=True)
    parser.add_argument("--declaration", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        value = record(
            environment=args.environment,
            declaration=args.declaration,
            run_id=os.environ["GITHUB_RUN_ID"],
            triggering_actor=os.environ["GITHUB_TRIGGERING_ACTOR"],
            actor=os.environ["GITHUB_ACTOR"],
            now=datetime.now(UTC).replace(microsecond=0),
            fetch=github(os.environ["GITHUB_TOKEN"]),
        )
        with args.output.open("x", encoding="utf-8") as stream:
            stream.write(json.dumps(value, indent=2) + "\n")
    except (ApprovalRefused, InputError, OSError, KeyError) as error:
        print(f"approval refused: {error}", file=sys.stderr)
        return 2
    print(json.dumps(value))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
