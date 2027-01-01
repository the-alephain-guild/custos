"""The pre-upgrade check judges every live instance as the upgraded host will."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

from custos.cli import subcommands
from custos.cli.subcommands import toolkit_identity as check_cli
from custos.core.runtime_admission import AdmissionDecision
from tests.fixtures.toolkit_identity import RC, release_bom, running

TARGET = "sha256:" + "7" * 64
REVISION = "f" * 40
SECRET = "fake-api-secret-that-must-not-leak-0002"


def _canonical(document: dict) -> str:
    return json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _material(directory: Path, instance: str, bom: dict, **extra: object) -> Path:
    canonical = _canonical(bom)
    material = {
        "deployment_instance_id": instance,
        "release_bom_canonical_json": canonical,
        "release_bom_digest": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        **extra,
    }
    path = directory / f"{instance}.json"
    path.write_text(json.dumps(material), encoding="utf-8")
    return path


def _admitted(_args: object, image_digest: str = TARGET) -> AdmissionDecision:
    return AdmissionDecision(
        "accepted",
        None,
        "none",
        datetime.now(UTC),
        candidate_digest=image_digest,
        source_revision=REVISION,
    )


def _args(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        runtime_promotion_receipt=tmp_path / "receipt.json",
        runtime_promotion_bundle=tmp_path / "bundle.json",
        runtime_sigstore_trusted_root=tmp_path / "root.json",
        runtime_image_digest=TARGET,
        runtime_source_revision=REVISION,
        runtime_revocation_list=tmp_path / "list.json",
        runtime_revocation_bundle=tmp_path / "list-bundle.json",
        production_state_root=tmp_path,
    )


def _three_instances(tmp_path: Path) -> list[Path]:
    return [
        _material(tmp_path, "consistent", release_bom()),
        _material(tmp_path, "toolkit-differs", release_bom(toolkit_wheel_sha256="e" * 64)),
        _material(tmp_path, "engine-differs", release_bom(engine_version="2.0.0rc5+sodex.2")),
    ]


def test_each_instance_is_judged_and_any_inconsistency_fails_the_check(tmp_path: Path) -> None:
    lines, overall = check_cli.run_check(
        _three_instances(tmp_path), _args(tmp_path), runtime=running(), load_admission=_admitted
    )

    assert [
        (line["deployment_instance_id"], line["state"], line["mismatches"]) for line in lines
    ] == [
        ("consistent", "consistent", []),
        ("toolkit-differs", "differs", ["toolkit_wheel"]),
        ("engine-differs", "differs", ["engine"]),
    ]
    assert lines[2]["refusal_reason"] == "runtime_engine_differs_from_build"
    assert lines[2]["build_engine_version"] == "2.0.0rc5+sodex.2"
    assert lines[0]["runtime_candidate_version"] == RC
    assert overall["overall"] == "fail"
    assert overall["not_consistent"] == ["toolkit-differs", "engine-differs"]
    assert overall["image_admitted"] is True


def test_an_image_without_a_runtime_promotion_receipt_fails_the_check(tmp_path: Path) -> None:
    materials = [_material(tmp_path, "consistent", release_bom())]

    # The real evaluation, given files that do not exist.
    lines, overall = check_cli.run_check(materials, _args(tmp_path), runtime=running())

    assert lines[0]["state"] == "consistent"
    assert overall["image_admitted"] is False
    assert overall["admission_error"] == "trusted_root_unreadable"
    assert overall["overall"] == "fail"


def test_a_receipt_for_another_image_does_not_admit_the_target(tmp_path: Path) -> None:
    _, overall = check_cli.run_check(
        [_material(tmp_path, "consistent", release_bom())],
        _args(tmp_path),
        runtime=running(),
        load_admission=partial(_admitted, image_digest="sha256:" + "6" * 64),
    )

    assert overall["image_admitted"] is False
    assert overall["overall"] == "fail"


def test_the_check_decides_as_a_start_of_this_image_would(tmp_path: Path, monkeypatch) -> None:
    from tests.live_admission_fixture import Host, running_image
    from tests.signed_file_fixture import Authority

    running_image(monkeypatch, tmp_path)
    host = Host(tmp_path / "host", Authority())
    args = SimpleNamespace(
        **{f"runtime_{name}": value for name, value in asdict(host.inputs).items()},
        production_state_root=host.state_root,
    )
    materials = [_material(tmp_path, "consistent", release_bom())]
    _, overall = check_cli.run_check(materials, args, runtime=running())
    assert (overall["overall"], overall["admission_error"]) == ("pass", None)
    assert not host.state_file.exists()

    host.publish(11, "candidate_digest")
    _, overall = check_cli.run_check(materials, args, runtime=running())
    assert (overall["overall"], overall["image_admitted"]) == ("fail", False)
    assert overall["admission_error"] == "revoked_candidate_digest"


def test_a_bom_that_differs_from_its_digest_is_unreadable(tmp_path: Path) -> None:
    path = _material(tmp_path, "tampered", release_bom())
    material = json.loads(path.read_text())
    material["release_bom_digest"] = "0" * 64
    path.write_text(json.dumps(material))

    lines, overall = check_cli.run_check(
        [path], _args(tmp_path), runtime=running(), load_admission=_admitted
    )

    assert lines[0]["state"] == "build_unreadable"
    assert overall["overall"] == "fail"


def test_the_qualification_hint_compares_with_the_target(tmp_path: Path) -> None:
    materials = [
        _material(
            tmp_path,
            "qualified-elsewhere",
            release_bom(),
            testnet_qualification={
                "runtime_image_digest": "sha256:" + "6" * 64,
                "engine_version": "2.0.0rc5+sodex.3",
            },
        ),
        _material(tmp_path, "no-hint", release_bom()),
    ]

    lines, _ = check_cli.run_check(
        materials, _args(tmp_path), runtime=running(), load_admission=_admitted
    )

    assert lines[0]["qualification_image_is_target"] is False
    assert lines[0]["qualification_engine_is_target"] is True
    assert lines[1]["qualification_image_is_target"] is None


def _main(tmp_path: Path, materials: list[Path]) -> list[str]:
    argv = ["toolkit-identity", "check"]
    for path in materials:
        argv += ["--material", str(path)]
    argv += [
        "--runtime-image-digest",
        TARGET,
        "--runtime-source-revision",
        REVISION,
        "--runtime-promotion-receipt",
        str(tmp_path / "receipt.json"),
        "--runtime-promotion-bundle",
        str(tmp_path / "bundle.json"),
        "--runtime-sigstore-trusted-root",
        str(tmp_path / "root.json"),
        "--runtime-revocation-list",
        str(tmp_path / "list.json"),
        "--runtime-revocation-bundle",
        str(tmp_path / "list-bundle.json"),
        "--production-state-root",
        str(tmp_path),
    ]
    return argv


def test_the_command_prints_one_line_per_instance_and_exits_by_the_overall_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        check_cli, "observe_runtime_toolkit_identity", lambda **_report: running()()
    )
    monkeypatch.setattr(check_cli, "_admission", _admitted)
    passing = [_material(tmp_path, "consistent", release_bom())]

    assert subcommands.main(_main(tmp_path, passing)) == 0
    printed = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [line.get("overall") for line in printed] == [None, "pass"]

    assert subcommands.main(_main(tmp_path, _three_instances(tmp_path))) == 1
    assert len(capsys.readouterr().out.splitlines()) == 4


def test_an_unreadable_material_file_is_a_usage_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        check_cli, "observe_runtime_toolkit_identity", lambda **_report: running()()
    )
    monkeypatch.setattr(check_cli, "_admission", _admitted)
    broken = tmp_path / "broken.json"
    broken.write_text("{not json")

    assert subcommands.main(_main(tmp_path, [broken])) == 2


def test_the_output_carries_no_credential_material(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        check_cli, "observe_runtime_toolkit_identity", lambda **_report: running()()
    )
    monkeypatch.setattr(check_cli, "_admission", _admitted)
    materials = [
        _material(
            tmp_path,
            "with-extras",
            release_bom(note=SECRET),
            credential={"api_secret": SECRET},
        )
    ]

    subcommands.main(_main(tmp_path, materials))

    assert SECRET not in capsys.readouterr().out


# The check and the live gate are one judgement.


@pytest.mark.parametrize(
    "bom",
    [
        release_bom(),
        release_bom(toolkit_wheel_sha256="e" * 64),
        release_bom(engine_version="2.0.0rc5+sodex.2"),
        release_bom(
            toolkit_coordinate="ghcr.io/example/custos-strategy-toolkit@sha256:" + "1" * 64
        ),
        {"engine_version": "2.0.0rc5+sodex.3"},
    ],
    ids=["consistent", "wheel", "engine", "manifest", "unreadable"],
)
@pytest.mark.asyncio
async def test_the_check_reports_what_the_live_gate_decides(tmp_path: Path, bom: dict) -> None:
    pytest.importorskip("nautilus_trader")
    from custos.core.engine_protocol import EngineDeploymentRefused
    from custos.engines.nautilus import host as nautilus_host
    from tests.engines.nautilus.test_toolkit_gate import _credential, _host, _live_spec
    from tests.fixtures.fake_live_node import FakeLiveNodeType
    from tests.fixtures.toolkit_identity import release_artifact
    from tests.test_nt_trading_node_host import _StrategyDouble

    (line,), _ = check_cli.run_check(
        [_material(tmp_path, "instance", bom)],
        _args(tmp_path),
        runtime=running(),
        load_admission=_admitted,
    )

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(nautilus_host, "LiveNode", FakeLiveNodeType)
        host = _host()
        spec = _live_spec("one-judgement")
        artifact = release_artifact(lambda: _StrategyDouble(spec), bom=bom)
        try:
            await host.deploy(spec, _credential(), artifact)
        except EngineDeploymentRefused as refused:
            gate = refused.reason_code
        else:
            gate = None
            await host.stop(spec["deployment_instance_id"])

    assert line["refusal_reason"] == gate


def test_diagnostics_go_to_standard_error_and_the_output_stays_one_line_per_instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The real observer, on an identity file it cannot trust."""

    from custos.core.toolkit_identity import observe_runtime_toolkit_identity

    broken = tmp_path / "toolkit-identity.json"
    broken.write_text('{"schema_version": 1}')
    monkeypatch.setattr(
        check_cli,
        "observe_runtime_toolkit_identity",
        partial(observe_runtime_toolkit_identity, broken),
    )
    monkeypatch.setattr(check_cli, "_admission", _admitted)
    materials = [_material(tmp_path, "consistent", release_bom())]

    assert subcommands.main(_main(tmp_path, materials)) == 1
    captured = capsys.readouterr()
    printed = [json.loads(line) for line in captured.out.splitlines()]
    assert [line.get("deployment_instance_id") for line in printed] == ["consistent", None]
    assert printed[0]["state"] == "runtime_source_build"
    assert printed[-1]["overall"] == "fail"
    assert json.loads(captured.err.splitlines()[-1])["diagnostic"] == (
        "runtime_toolkit_identity_untrusted"
    )


def test_an_identity_that_cannot_be_examined_still_gives_every_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A permission error on the identity path is a diagnostic, not a crash."""

    from custos.core.toolkit_identity import observe_runtime_toolkit_identity

    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "toolkit-identity.json").write_text("{}")
    monkeypatch.setattr(
        check_cli,
        "observe_runtime_toolkit_identity",
        partial(observe_runtime_toolkit_identity, locked / "toolkit-identity.json"),
    )
    monkeypatch.setattr(check_cli, "_admission", _admitted)
    materials = [_material(tmp_path, "consistent", release_bom())]
    locked.chmod(0)
    try:
        code = subcommands.main(_main(tmp_path, materials))
    finally:
        locked.chmod(0o755)

    captured = capsys.readouterr()
    printed = [json.loads(line) for line in captured.out.splitlines()]
    assert code == 1
    assert [line.get("state") for line in printed[:-1]] == ["runtime_source_build"]
    assert printed[-1]["overall"] == "fail"
    assert json.loads(captured.err.splitlines()[-1])["error_type"] == "PermissionError"
