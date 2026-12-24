"""Run the matrix against one image on this host and write its result file."""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
import time
import traceback
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from importlib.abc import MetaPathFinder
from pathlib import Path
from typing import Any

from acceptance.runtime import fixtures, results, wire
from acceptance.runtime.containers import docker
from acceptance.runtime.disclosure import Curtain, Screen
from acceptance.runtime.matrix import SCENARIOS
from acceptance.runtime.scenarios import GROUPS, Group, Subject, bench

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "docs/authority/runner-fact-capability-manifest-v1.json"


class _NoRunnerImports(MetaPathFinder):
    """The host may have the Runner's packages installed; this run must not use them."""

    def find_spec(self, fullname: str, path: object = None, target: object = None) -> None:
        if fullname.split(".")[0] in {"custos", "custos_toolkit", "custos_toolkit_nautilus"}:
            raise ImportError(f"acceptance must not import {fullname}")


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _row(scenario: str, status: str, started: str, failure: str | None) -> dict[str, Any]:
    return {
        "id": scenario, "status": status, "observations": [], "failure": failure,
        "started_at": started, "finished_at": _now(),
    }  # fmt: skip


def run_group(group: Group, expected: Sequence[str], subject: Subject) -> list[dict[str, Any]]:
    """Every scenario of the group gets a row, also when the group ends early."""
    rows: list[dict[str, Any]] = []
    started = _now()
    failure = "the group ended without reaching this scenario"
    try:
        with bench(subject) as prepared:
            for scenario in group(prepared, subject.note):
                if scenario != expected[len(rows)]:
                    raise RuntimeError(f"{scenario} is out of order")
                rows.append(_row(scenario, results.PASSED, started, None))
                started = _now()
    except Exception as error:  # noqa: BLE001 - whatever ends a scenario is its failure
        failure = f"{type(error).__name__}: {error}"[:1000]
        traceback.print_exc(file=sys.stderr)
    for position, scenario in enumerate(expected[len(rows) :]):
        status = results.NOT_RUN if position else results.FAILED
        rows.append(
            _row(scenario, status, started, "an earlier step failed" if position else failure)
        )
    for row in rows:
        seen = subject.observations.get(row["id"], [])
        row["observations"] = [subject.curtain.mask(text) for text in seen]
        row["failure"] = row["failure"] and subject.curtain.mask(row["failure"])
    return rows


def run(subject: Subject, run_id: str, *, workers: int, only: Sequence[str] = ()) -> dict[str, Any]:
    chosen = {
        group: expected for group, expected in GROUPS.items()
        if not only or set(only) & set(expected)
    }  # fmt: skip
    started = _now()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(run_group, group, ids, subject) for group, ids in chosen.items()]
        rows = {row["id"]: row for future in futures for row in future.result()}
    # What the candidate itself signed about its runtime, the same in every group.
    declared = {
        wire.canonical(
            {
                "runtime": manifest["runtime"],
                "capability_contract_digest": wire.capability_contract_digest(manifest),
            }
        )
        for manifest in subject.capabilities
    }
    # Without one answer there is still a result, with its failures, but no runtime in it.
    unclear = wire.canonical({"runtime": None, "capability_contract_digest": None})
    stated = declared.pop() if len(declared) == 1 else unclear
    engine = json.loads(docker("version", "--format", "{{json .Server}}").stdout)
    return {
        "schema_version": 1,
        "kind": results.KIND,
        "acceptance_run_id": run_id,
        "candidate": {
            "index_digest": subject.index_digest,
            "source_revision": subject.source_revision,
            "platform": subject.platform,
            "image": subject.image,
        },
        "declared": json.loads(stated),
        "fixture_set": {"digest": subject.fixtures.digest, "profile": subject.fixtures.profile},
        "environment": {
            "docker": str(engine["Version"]),
            "kernel": str(engine["KernelVersion"]),
            "broker_image": subject.broker_image,
        },
        "started_at": started,
        "finished_at": _now(),
        "scenarios": [rows[name] for name in SCENARIOS if name in rows],
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True, help="the candidate, already on this host")
    parser.add_argument("--index-digest", required=True)
    parser.add_argument("--source-revision", required=True)
    parser.add_argument("--fixture-layout", type=Path, required=True)
    parser.add_argument("--fixture-digest", required=True)
    parser.add_argument("--broker-image", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--only", action="append", default=[], choices=sorted(SCENARIOS))
    args = parser.parse_args(argv)

    sys.meta_path.insert(0, _NoRunnerImports())
    # Reading the set reports digests and case names only. After this nothing is shown
    # that was not compared with it, whatever fails and wherever.
    fixture_set = fixtures.read(args.fixture_layout, args.fixture_digest)
    curtain = Curtain(fixture_set)
    screens = Screen(sys.stdout, curtain), Screen(sys.stderr, curtain)
    with contextlib.redirect_stdout(screens[0]), contextlib.redirect_stderr(screens[1]):
        try:
            return _accept(args, fixture_set, curtain)
        except Exception:  # noqa: BLE001 - the traceback has to pass the screen too
            traceback.print_exc()
            return 1
        finally:
            for screen in screens:
                screen.finish()


def _accept(args: argparse.Namespace, fixture_set: fixtures.FixtureSet, curtain: Curtain) -> int:
    began = time.monotonic()
    fixtures.require_contracts(fixture_set, ROOT)
    details = json.loads(docker("image", "inspect", args.image).stdout)[0]
    subject = Subject(
        image=args.image,
        index_digest=args.index_digest,
        source_revision=args.source_revision,
        broker_image=args.broker_image,
        fixtures=fixture_set,
        curtain=curtain,
        manifest=json.loads(MANIFEST.read_bytes()),
        platform=f"{details['Os']}/{details['Architecture']}",
    )
    document = run(subject, args.run_id, workers=args.workers, only=args.only)
    args.output.write_bytes(results.render(document))
    for row in document["scenarios"]:
        print(f"{row['status']:8} {row['id']}  {row['failure'] or ''}".rstrip())
    print(f"{len(document['scenarios'])} scenarios in {time.monotonic() - began:.0f}s")
    try:
        results.require_complete(document)
    except results.ResultError as error:
        print(f"not acceptable: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
