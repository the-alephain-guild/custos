"""The acceptance program on its own: its matrix, its fixtures and its verdicts."""

from __future__ import annotations

import ast
import copy
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from acceptance.runtime import fixtures, results, wire
from acceptance.runtime.matrix import DEFERRED, SCENARIOS
from acceptance.runtime.scenarios import GROUPS
from custos.core import nats_transport, runner_command_intake, runner_fact
from tests import _runtime_acceptance_fixtures as local
from tests.runtime_acceptance_result import result

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = sorted((ROOT / "acceptance").rglob("*.py"))
FORBIDDEN = {"custos", "custos_toolkit", "custos_toolkit_nautilus", "tests", "scripts"}


# The program knows the runner only from the outside -----------------------------------


def _imports(source: str) -> set[str]:
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "relative imports hide what is imported"
            found.add(str(node.module).split(".")[0])
    return found


def test_the_program_imports_nothing_of_the_runner() -> None:
    assert len(PROGRAM) > 8
    for path in PROGRAM:
        source = path.read_text()
        assert not _imports(source) & FORBIDDEN, path
        assert "import_module" not in source and "__import__" not in source, path


@pytest.mark.parametrize("module", ["custos.core", "custos_toolkit"])
def test_the_program_refuses_the_runner_even_when_it_is_installed(module: str) -> None:
    code = (
        "import sys; from acceptance.runtime.__main__ import _NoRunnerImports;"
        f"sys.meta_path.insert(0, _NoRunnerImports()); import {module}"
    )
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True)
    assert done.returncode == 1 and "acceptance must not import" in done.stderr


# Every scenario is run, and a receipt needs all of them -------------------------------


def test_the_groups_cover_the_matrix_once() -> None:
    listed = [scenario for expected in GROUPS.values() for scenario in expected]
    assert sorted(listed) == sorted(SCENARIOS) and len(listed) == len(set(listed)) == 25
    assert len(DEFERRED) == len(set(DEFERRED)) == 7


def test_a_complete_result_is_accepted() -> None:
    document = results.parse(results.render(result()))
    results.require_complete(document)


def _drop(rows: list[dict[str, Any]]) -> None:
    rows.pop(3)


def _repeat(rows: list[dict[str, Any]]) -> None:
    rows.append(copy.deepcopy(rows[0]))


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (_drop, "scenarios are missing"),
        (_repeat, "a scenario is listed twice"),
        (lambda rows: rows[0].update(id="invented"), "scenarios are missing"),
        (lambda rows: rows.append({**rows[0], "id": "invented"}), "not in the matrix: invented"),
        (lambda rows: rows[4].update(status="failed", failure="x"), "scenarios did not pass"),
        (lambda rows: rows[4].update(status="not_run", failure="x"), "scenarios did not pass"),
        (lambda rows: rows[4].update(failure="x"), "passed with a failure"),
        (lambda rows: rows[4].update(observations=[]), "passed without an observation"),
    ],
)
def test_an_incomplete_result_is_refused(change: Any, message: str) -> None:
    document = result()
    change(document["scenarios"])
    with pytest.raises(results.ResultError, match=message):
        results.require_complete(results.parse(results.render(document)))


def test_a_result_without_one_declared_runtime_is_refused() -> None:
    document = result()
    document["declared"] = {"runtime": None, "capability_contract_digest": None}
    with pytest.raises(results.ResultError, match="exactly one runtime"):
        results.require_complete(results.parse(results.render(document)))


def test_a_result_with_another_shape_is_refused() -> None:
    extra = result()
    extra["accepted"] = True
    status = result()
    status["scenarios"][0]["status"] = "skipped"
    for raw in (
        b"not json",
        b"[]",
        results.render(extra),
        results.render(status),
        results.render(result()).replace(b'"schema_version": 1', b'"kind": "x"'),
        results.render({**result(), "schema_version": 2}),
        results.render({**result(), "finished_at": "2026-09-28T22:00:00Z"}),
    ):
        with pytest.raises(results.ResultError):
            results.parse(raw)


def test_a_group_that_ends_early_still_reports_every_scenario(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import nullcontext
    from types import SimpleNamespace

    from acceptance.runtime import __main__ as program

    monkeypatch.setattr(program, "bench", lambda subject: nullcontext(None))

    def group(prepared: Any, note: Any) -> Any:
        yield "one"
        raise RuntimeError("the runner stopped")

    subject: Any = SimpleNamespace(
        note=None,
        observations={"one": ["seen"]},
        curtain=SimpleNamespace(mask=lambda text: text),
    )
    rows = program.run_group(group, ["one", "two", "three"], subject)
    assert [(row["id"], row["status"]) for row in rows] == [
        ("one", "passed"),
        ("two", "failed"),
        ("three", "not_run"),
    ]
    assert rows[1]["failure"] == "RuntimeError: the runner stopped"


# The signed fixture set ---------------------------------------------------------------


@pytest.fixture(scope="module")
def layout(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str]:
    root = tmp_path_factory.mktemp("fixtures") / "layout"
    return root, local.build(root)


def _republish(layout: Path, digest: str, target: Path, change: Any) -> str:
    """The same set with a changed config, under its own consistent digests."""
    blobs = target / "blobs" / "sha256"
    blobs.mkdir(parents=True)
    for blob in (layout / "blobs" / "sha256").iterdir():
        (blobs / blob.name).write_bytes(blob.read_bytes())
    manifest = json.loads((blobs / digest[7:]).read_bytes())
    config = json.loads((blobs / manifest["config"]["digest"][7:]).read_bytes())
    change(config)
    raw = wire.canonical(config)
    (blobs / wire.sha256(raw)).write_bytes(raw)
    manifest["config"].update(digest=f"sha256:{wire.sha256(raw)}", size=len(raw))
    raw = wire.canonical(manifest)
    (blobs / wire.sha256(raw)).write_bytes(raw)
    return f"sha256:{wire.sha256(raw)}"


def test_a_local_fixture_set_never_calls_itself_published(layout: tuple[Path, str]) -> None:
    found = fixtures.read(*layout)
    assert found.profile == fixtures.LOCAL != fixtures.PUBLISHED
    fixtures.require_contracts(found, ROOT)


def test_a_changed_or_missing_fixture_blob_is_refused(
    layout: tuple[Path, str], tmp_path: Path
) -> None:
    root, digest = layout
    for index, blob in enumerate(sorted((root / "blobs" / "sha256").iterdir())):
        target = tmp_path / str(index)
        _republish(root, digest, target, lambda config: None)
        copied = target / "blobs" / "sha256" / blob.name
        copied.write_bytes(blob.read_bytes() + b" ")
        with pytest.raises(fixtures.FixtureError, match="differs from its digest"):
            fixtures.read(target, digest)
        copied.unlink()
        with pytest.raises(fixtures.FixtureError, match="missing"):
            fixtures.read(target, digest)


def test_another_fixture_digest_is_refused(layout: tuple[Path, str]) -> None:
    for digest in ("sha256:" + "0" * 64, "latest", ""):
        with pytest.raises(fixtures.FixtureError):
            fixtures.read(layout[0], digest)


def test_a_closed_fixture_window_is_refused(layout: tuple[Path, str]) -> None:
    now = datetime.now(UTC)
    for moment in (now - timedelta(days=3650), now + timedelta(days=3650)):
        with pytest.raises(fixtures.FixtureError, match="window"):
            fixtures.read(*layout, now=moment)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda c: c.update(profile="trusted"), "version or profile"),
        (lambda c: c["files"].pop(), "file list"),
        (lambda c: c["cases"].append(c["cases"][0]), "repeats a case"),
        (lambda c: c.pop("window"), "malformed"),
    ],
)
def test_a_fixture_set_with_another_form_is_refused(
    layout: tuple[Path, str], tmp_path: Path, change: Any, message: str
) -> None:
    digest = _republish(*layout, tmp_path, change)
    with pytest.raises(fixtures.FixtureError, match=message):
        fixtures.read(tmp_path, digest)


def _other_revision(config: dict[str, Any]) -> None:
    row = config["contracts"]["alephain.custos.runner_fact_batch.v1"]
    row["revision"] += 1


def _other_bytes(config: dict[str, Any]) -> None:
    inputs = config["contracts"]["alephain.crucible.runner_deployment_command.v1"]["inputs"]
    inputs[next(iter(inputs))] = "sha256:" + "0" * 64


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (_other_revision, "fixtures use revision"),
        (_other_bytes, "has other files in the candidate"),
        (lambda c: c.update(contracts={}), "names no contracts"),
        (lambda c: c["contracts"].update(other={"revision": 1, "inputs": {}}), "not register"),
    ],
)
def test_fixtures_for_other_contract_bytes_are_refused(
    layout: tuple[Path, str], tmp_path: Path, change: Any, message: str
) -> None:
    found = fixtures.read(tmp_path, _republish(*layout, tmp_path, change))
    with pytest.raises(fixtures.FixtureError, match=message):
        fixtures.require_contracts(found, ROOT)


def test_local_events_are_written_byte_for_byte_like_the_owners() -> None:
    golden = json.loads(local.GOLDEN.read_bytes())["cases"]
    assert golden
    for case in golden:
        event = local.encode(case["event_document"])
        assert wire.command_fingerprint(case["subject"], event) == case["command_fingerprint"]
    policy = local._policy_event(
        local.RUNNER_A, revision=2, previous={"revision": 1, "policy_id": "x", "policy_digest": "y"}
    )[1]
    written = json.loads(local.encode(policy))["payload"]["policy"]
    assert list(written) == sorted(written)
    assert list(written["previous"]) == ["policy_digest", "policy_id", "revision"]


# The restated wire formats agree with the runner's ------------------------------------


@pytest.mark.parametrize("mode", ["sandbox", "testnet", "live"])
def test_transport_scopes_agree_with_the_runner(mode: str) -> None:
    runner = uuid4()
    scope = ("acme", str(runner), mode)
    expected = nats_transport._expected_permission_profile("acme", runner, mode)
    assert wire.permission_profile(*scope) == expected
    assert wire.durable_config(*scope) == nats_transport._expected_durable_config(
        "acme", runner, mode
    )


def test_command_fingerprints_agree_with_the_runner() -> None:
    subject, event = "crucible.runner.command.v1.acme.x.sandbox", b'{"a":"\xc3\xa9"}'
    assert wire.command_fingerprint(
        subject, event
    ) == runner_command_intake.compute_command_fingerprint(
        subject=subject, verified_exact_event_bytes=event
    )


def test_a_fact_batch_is_believed_only_with_the_enrolled_key() -> None:
    key, other = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes_raw()
    identity = runner_fact.RunnerFactIdentity(key, wire.key_id(public))
    facts = [{"kind": "health"}]
    header = {"key_id": identity.key_id, "payload_digest": wire.digest(facts), "sequence": 1}
    batch = {
        **header,
        "facts": facts,
        "signature": identity.sign_batch_payload(runner_fact._canonical_json_bytes(header)),
    }
    assert wire.fact_batch(wire.canonical(batch), public) == batch
    for changed in ({"facts": []}, {"sequence": 2}, {"signature": wire.b64url(b"0" * 64)}):
        with pytest.raises(ValueError):
            wire.fact_batch(wire.canonical({**batch, **changed}), public)
    with pytest.raises(ValueError, match="another key"):
        wire.fact_batch(wire.canonical(batch), other.public_key().public_bytes_raw())
    with pytest.raises(ValueError, match="canonical"):
        wire.fact_batch(json.dumps(batch).encode(), public)


def test_a_capability_contract_ignores_only_who_runs_it() -> None:
    manifest = json.loads(
        (ROOT / "docs/authority/runner-fact-capability-manifest-v1.json").read_bytes()
    )
    digest = wire.capability_contract_digest(manifest)
    bound = {**manifest, "agent_version": "9.9.9", "health_scope_bindings": []}
    assert wire.capability_contract_digest(bound) == digest
    for name in set(manifest) - {"agent_version", "runtime"}:
        if name.endswith("_scope_bindings"):
            continue
        assert wire.capability_contract_digest({**manifest, name: "changed"}) != digest, name


def test_binding_evidence_agrees_with_the_runner() -> None:
    command = json.loads(local.GOLDEN.read_bytes())["cases"][0]["event_document"]["payload"]
    base = json.loads(
        (ROOT / "docs/authority/runner-fact-capability-manifest-v1.json").read_bytes()
    )
    manifest = wire.bound_manifest(base, [command])
    tenant, runner = command["tenant_id"], command["runner_id"]
    bindings = runner_fact.normalize_capability_scope_bindings(manifest)
    assert wire.binding_evidence_digest(tenant, runner, manifest) == (
        runner_fact.capability_binding_evidence_digest(tenant, UUID(runner), bindings)
    )
