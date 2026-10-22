"""The runtime toolkit identity, the build identity and the judgement between them."""

from __future__ import annotations

import importlib.metadata
import json
from pathlib import Path

import pytest
import structlog

from custos.core.toolkit_identity import (
    BuildToolkitIdentity,
    Mismatch,
    RuntimeToolkitIdentity,
    ToolkitConsistencyState,
    build_identity_from_activation_root,
    build_identity_from_release_bom,
    build_identity_from_wheel_metadata,
    judge,
    observe_runtime_toolkit_identity,
)

RC = "0.1.0rc10"
MANIFEST = "sha256:" + "9" * 64
WHEEL = "a" * 64
ENGINE = "2.0.0rc5+sodex.3"


def _installed(versions: dict[str, str]):
    def version(name: str) -> str:
        if name not in versions:
            raise importlib.metadata.PackageNotFoundError(name)
        return versions[name]

    return version


INSTALLED_RC = _installed(
    {
        "custos-strategy-toolkit": RC,
        "custos-strategy-toolkit-nautilus": RC,
        "nautilus-trader": ENGINE,
    }
)


def _identity_file(directory: Path, **overrides: object) -> Path:
    document = {
        "schema_version": 1,
        "candidate_version": RC,
        "manifest_digest": MANIFEST,
        "receipt_sha256": "b" * 64,
        "source_commit": "c" * 40,
        "base_contracts_wheel_sha256": "d" * 64,
        "nautilus_wheel_sha256": WHEEL,
        **overrides,
    }
    path = directory / "toolkit-identity.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def _runtime(**overrides: object) -> RuntimeToolkitIdentity:
    values: dict[str, object] = {
        "trusted": True,
        "candidate_version": RC,
        "manifest_digest": MANIFEST,
        "nautilus_wheel_sha256": WHEEL,
        "engine_version": ENGINE,
        **overrides,
    }
    return RuntimeToolkitIdentity(**values)  # type: ignore[arg-type]


def _bom(**overrides: object) -> dict[str, object]:
    return {
        "toolkit_coordinate": f"ghcr.io/example/custos-strategy-toolkit@{MANIFEST}",
        "toolkit_wheel_sha256": WHEEL,
        "engine_version": ENGINE,
        **overrides,
    }


# FM-19-4: the runtime identity.


def test_an_identity_that_agrees_with_the_installed_toolkit_is_the_runtime_rc(
    tmp_path: Path,
) -> None:
    runtime = observe_runtime_toolkit_identity(_identity_file(tmp_path), INSTALLED_RC)

    assert runtime == _runtime()


def test_no_identity_file_is_a_source_build(tmp_path: Path) -> None:
    with structlog.testing.capture_logs() as logs:
        runtime = observe_runtime_toolkit_identity(tmp_path / "absent.json", INSTALLED_RC)

    assert runtime.trusted is False
    assert runtime.candidate_version is None
    assert runtime.engine_version == ENGINE
    assert logs == []


def test_an_identity_the_installed_versions_contradict_is_untrusted_and_logged(
    tmp_path: Path,
) -> None:
    installed = _installed(
        {
            "custos-strategy-toolkit": "0.1.0",
            "custos-strategy-toolkit-nautilus": RC,
            "nautilus-trader": ENGINE,
        }
    )
    with structlog.testing.capture_logs() as logs:
        runtime = observe_runtime_toolkit_identity(_identity_file(tmp_path), installed)

    assert runtime.trusted is False
    assert runtime.candidate_version is None
    assert runtime.manifest_digest is None
    assert [(e["event"], e["log_level"]) for e in logs] == [
        ("runtime_toolkit_identity_untrusted", "error")
    ]


def test_an_identity_file_that_is_a_symbolic_link_is_untrusted_and_logged(
    tmp_path: Path,
) -> None:
    target = _identity_file(tmp_path)
    link = tmp_path / "linked-identity.json"
    link.symlink_to(target)
    with structlog.testing.capture_logs() as logs:
        runtime = observe_runtime_toolkit_identity(link, INSTALLED_RC)

    assert runtime.trusted is False
    assert [e["event"] for e in logs] == ["runtime_toolkit_identity_untrusted"]


# FM-19-5: the judgement.


def test_a_release_built_on_the_running_toolkit_and_engine_is_consistent() -> None:
    result = judge(build_identity_from_release_bom(_bom()), _runtime())

    assert result.state is ToolkitConsistencyState.CONSISTENT
    assert result.mismatches == ()
    assert result.refusal_reason() is None


def test_the_same_manifest_with_another_adapter_wheel_differs() -> None:
    result = judge(build_identity_from_release_bom(_bom(toolkit_wheel_sha256="e" * 64)), _runtime())

    assert result.state is ToolkitConsistencyState.DIFFERS
    assert result.mismatches == (Mismatch.TOOLKIT_WHEEL,)
    assert result.refusal_reason() == "runtime_toolkit_differs_from_build"


def test_the_same_toolkit_on_another_engine_differs_by_the_engine_only() -> None:
    result = judge(
        build_identity_from_release_bom(_bom(engine_version="2.0.0rc5+sodex.2")), _runtime()
    )

    assert result.state is ToolkitConsistencyState.DIFFERS
    assert result.mismatches == (Mismatch.ENGINE,)
    assert result.refusal_reason() == "runtime_engine_differs_from_build"


def test_another_manifest_differs_by_the_manifest() -> None:
    result = judge(
        build_identity_from_release_bom(
            _bom(toolkit_coordinate="ghcr.io/example/custos-strategy-toolkit@sha256:" + "1" * 64)
        ),
        _runtime(),
    )

    assert result.mismatches == (Mismatch.TOOLKIT_MANIFEST,)


@pytest.mark.parametrize(
    "missing", ["toolkit_coordinate", "toolkit_wheel_sha256", "engine_version"]
)
def test_a_bom_without_a_toolkit_field_is_unreadable(missing: str) -> None:
    bom = _bom()
    del bom[missing]

    result = judge(build_identity_from_release_bom(bom), _runtime())

    assert result.state is ToolkitConsistencyState.BUILD_UNREADABLE
    assert result.refusal_reason() == "build_toolkit_unreadable"


def test_a_source_build_runtime_is_neither_consistent_nor_given_a_version() -> None:
    result = judge(build_identity_from_release_bom(_bom()), _runtime(trusted=False))

    assert result.state is ToolkitConsistencyState.RUNTIME_SOURCE_BUILD
    assert result.runtime_candidate_version is None
    assert result.refusal_reason() == "runtime_toolkit_source_build"


def _metadata(*requires: str) -> str:
    lines = ["Metadata-Version: 2.1", "Name: example-strategy", "Version: 2.1.1"]
    lines += [f"Requires-Dist: {requirement}" for requirement in requires]
    return "\n".join(lines) + "\n\n"


def test_a_development_snapshot_pinned_to_the_running_rc_and_engine_is_consistent() -> None:
    build = build_identity_from_wheel_metadata(
        _metadata(f"custos-strategy-toolkit=={RC}", f"nautilus-trader=={ENGINE}")
    )

    assert judge(build, _runtime()).state is ToolkitConsistencyState.CONSISTENT


def test_a_development_snapshot_pinned_to_another_toolkit_and_engine_differs() -> None:
    build = build_identity_from_wheel_metadata(
        _metadata(
            "custos_strategy_toolkit (==0.1.0)",
            "nautilus-trader[sodex]==2.0.0rc5+sodex.1 ; python_version >= '3.12'",
        )
    )
    result = judge(build, _runtime())

    assert result.state is ToolkitConsistencyState.DIFFERS
    assert result.mismatches == (Mismatch.TOOLKIT_VERSION, Mismatch.ENGINE)


@pytest.mark.parametrize(
    "requires",
    [
        ("nautilus-trader==2.0.0rc5+sodex.3",),
        (f"custos-strategy-toolkit=={RC}",),
        (f"custos-strategy-toolkit>={RC}", "nautilus-trader==2.0.0rc5+sodex.3"),
    ],
)
def test_a_development_snapshot_without_both_exact_pins_is_unreadable(
    requires: tuple[str, ...],
) -> None:
    result = judge(build_identity_from_wheel_metadata(_metadata(*requires)), _runtime())

    assert result.state is ToolkitConsistencyState.BUILD_UNREADABLE


def test_a_development_build_identity_is_read_from_the_activated_wheel(tmp_path: Path) -> None:
    dist_info = tmp_path / "example_strategy-2.1.1.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(
        _metadata(f"custos-strategy-toolkit=={RC}", "nautilus-trader==2.0.0rc5+sodex.1"),
        encoding="utf-8",
    )

    build = build_identity_from_activation_root(tmp_path)

    assert build == BuildToolkitIdentity(
        "development", toolkit_version=RC, engine_version="2.0.0rc5+sodex.1"
    )


def test_the_engine_is_compared_for_a_source_build_too() -> None:
    build = build_identity_from_wheel_metadata(
        _metadata(f"custos-strategy-toolkit=={RC}", "nautilus-trader==2.0.0rc5+sodex.1")
    )
    result = judge(build, _runtime(trusted=False, candidate_version=None))

    assert result.state is ToolkitConsistencyState.RUNTIME_SOURCE_BUILD
    assert result.mismatches == (Mismatch.ENGINE,)


# FM-19-10: the interface the decision-mode and strategy-log gates read.


def test_a_consistent_live_judgement_names_the_runtime_candidate(tmp_path: Path) -> None:
    runtime = observe_runtime_toolkit_identity(_identity_file(tmp_path), INSTALLED_RC)

    result = judge(build_identity_from_release_bom(_bom()), runtime)

    assert result.consistent is True
    assert result.runtime_candidate_version == RC


def test_an_untrusted_runtime_gives_no_candidate_version_rather_than_a_default(
    tmp_path: Path,
) -> None:
    installed = _installed(
        {
            "custos-strategy-toolkit": "0.1.0",
            "custos-strategy-toolkit-nautilus": "0.1.0",
            "nautilus-trader": ENGINE,
        }
    )
    runtime = observe_runtime_toolkit_identity(_identity_file(tmp_path), installed)

    result = judge(build_identity_from_release_bom(_bom()), runtime)

    assert result.consistent is False
    assert result.runtime_candidate_version is None
