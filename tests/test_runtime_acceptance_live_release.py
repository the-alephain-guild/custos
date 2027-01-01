"""A published acceptance set must be able to resolve its own live command offline."""

import base64
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from acceptance.runtime import fixtures, wire
from acceptance.runtime.disclosure import Curtain
from acceptance.runtime.scenarios import _install_live_release
from custos.artifacts.immutable_material import RegistryStrategyReleaseMaterializerV1
from custos.artifacts.policy import verify_signed_release_policy
from custos.contracts.crucible_runner_command import CrucibleRunnerDeploymentCommandV1
from custos.core.runner_material_authority import parse_strategy_release_material_resolution
from tests import _runtime_acceptance_fixtures as local
from tests.test_artifact_release_policy import _signed_policy
from tests.test_runner_material_authority import _strategy_material_fixture


@pytest.fixture
def sample(tmp_path):
    layout = tmp_path / "local"
    original = fixtures.read(layout, local.build(layout))
    command, response = _strategy_material_fixture()
    material = response["strategy_release_material"]
    key = Ed25519PrivateKey.generate()
    case = original["start-live"]
    event = case.event
    payload = event["payload"]
    spec = payload["deployment_spec"]
    spec["artifact_source"] = command.artifact_source.model_dump(mode="json")
    payload["deployment_spec_digest"] = wire.digest(spec)
    case = replace(case, envelope=local.sign(key, case.subject, event, local.KEY_ID))
    cases = dict(original.cases, **{"start-live": case})
    policy_key = Ed25519PrivateKey.generate()
    policy, _ = _signed_policy(
        now=datetime.now(UTC), root_bytes=b"test-root", private_key=policy_key
    )
    files = {
        "material.json": wire.canonical(material),
        "strategy.whl": b"strategy-wheel",
        "bundle.json": b"sigstore-bundle",
        "root.json": b"test-root",
        "policy.json": policy,
        "policy.pub": base64.b64encode(policy_key.public_key().public_bytes_raw()),
    }
    ref = {
        "artifact_digest": "sha256:" + wire.sha256(files["strategy.whl"]),
        "manifest_digest": "sha256:" + material["snapshot"]["manifest_digest"],
        "bom_digest": "sha256:" + material["snapshot"]["release_bom_digest"],
    }
    return replace(original, cases=cases, profile=fixtures.PUBLISHED), files, [ref]


@pytest.mark.asyncio
async def test_runtime_parser_reads_the_release_bound_to_the_exact_command(sample, tmp_path):
    fixture, files, refs = sample
    release = fixtures.live_release(fixture.cases, files, refs)
    fixture = replace(fixture, release=release)
    runner = SimpleNamespace(
        world=SimpleNamespace(lab=Mock()),
        state="state",
        inputs="inputs",
        tenancy=SimpleNamespace(materials={}),
    )
    args = _install_live_release(runner, fixture)
    assert args[args.index("--artifact-release-policy-key-id") + 1] == "release-policy-root-1"
    cache, inputs = [call.args[1] for call in runner.world.lab.write.call_args_list]
    assert set(inputs) == {"root.json", "policy.pub", "policy.json"}
    verify_signed_release_policy(
        inputs["policy.json"].content,
        authority_key_id=release.policy_key,
        authority_public_key=Ed25519PublicKey.from_public_bytes(
            base64.b64decode(inputs["policy.pub"].content)
        ),
        sigstore_trusted_root_bytes=inputs["root.json"].content,
        now=datetime.now(UTC),
    )
    assert len(cache) == 3
    assert all(
        path == "artifacts/cache/sha256/" + wire.sha256(item.content)
        for path, item in cache.items()
    )
    case = fixture["start-live"]
    command = CrucibleRunnerDeploymentCommandV1.from_verified_signed_envelope(
        signed_envelope_bytes=case.envelope, subject=case.subject
    )
    result = parse_strategy_release_material_resolution(
        runner.tenancy.materials[case.fingerprint],
        command=command,
        command_fingerprint=case.fingerprint,
    )
    assert result.release_statement_bytes == release.blobs()[2]
    for path, item in cache.items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(item.content)
    transport = Mock()
    transport.fetch_blob.side_effect = AssertionError("unexpected external pull")
    materializer = RegistryStrategyReleaseMaterializerV1(
        cache_root=tmp_path / "artifacts/cache",
        transport=transport,
    )
    resolved = await materializer.materialize(
        release_authority=result.release_authority,
        authority_statement_bytes=result.release_statement_bytes,
    )
    assert resolved.member_paths["strategy.whl"].read_bytes() == files["strategy.whl"]
    assert resolved.detached_bundle_path.read_bytes() == files["bundle.json"]
    transport.fetch_blob.assert_not_called()
    assert "strategy-wheel" not in Curtain(fixture).mask("strategy-wheel")


@pytest.mark.parametrize(
    "name",
    ["material.json", "strategy.whl", "bundle.json", "root.json", "policy.json", "policy.pub"],
)
def test_missing_live_input_is_not_an_admission_result(sample, name):
    fixture, files, refs = sample
    del files[name]
    with pytest.raises(fixtures.FixtureError):
        fixtures.live_release(fixture.cases, files, refs)


@pytest.mark.parametrize("name", ["strategy.whl", "bundle.json", "root.json", "policy.pub"])
def test_damaged_input_is_refused_before_start(sample, name):
    fixture, files, refs = sample
    files[name] = b"other"
    with pytest.raises(fixtures.FixtureError):
        fixtures.live_release(fixture.cases, files, refs)


def test_another_well_formed_policy_key_is_rejected(sample):
    fixture, files, refs = sample
    files["policy.pub"] = base64.b64encode(
        Ed25519PrivateKey.generate().public_key().public_bytes_raw()
    )
    with pytest.raises(fixtures.FixtureError, match="policy signature"):
        fixtures.live_release(fixture.cases, files, refs)


def test_command_and_bom_from_different_releases_are_refused(sample):
    fixture, files, refs = sample
    refs[0]["bom_digest"] = "sha256:" + "c" * 64
    with pytest.raises(fixtures.FixtureError):
        fixtures.live_release(fixture.cases, files, refs)


def test_a_sandbox_policy_is_not_the_live_control(sample):
    fixture, files, refs = sample
    cases = {**fixture.cases, "policy-live": fixture["policy"]}
    with pytest.raises(fixtures.FixtureError):
        fixtures.live_release(cases, files, refs)
