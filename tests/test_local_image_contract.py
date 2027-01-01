from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

MAKEFILE = Path(__file__).resolve().parents[1] / "Makefile"


def test_makefile_defines_local_v030_image_contract() -> None:
    text = MAKEFILE.read_text()

    assert "LOCAL_IMAGE ?= custos-runner:v0.9.0" in text
    assert "docker-build-local-v030:" in text
    assert "verify-local-v030:" in text
    assert "org.opencontainers.image.revision" in text
    assert "CUSTOS_TEST_IMAGE=$(LOCAL_IMAGE)" in text
    assert "verify-runtime-existing" in text


def test_generic_docker_build_injects_source_revision() -> None:
    text = MAKEFILE.read_text()
    start = text.index("docker-build: dist")
    end = text.index("docker-build-local-v030:", start)
    block = text[start:end]

    assert "--label org.opencontainers.image.revision=$(SOURCE_REVISION)" in block


def test_local_consumer_build_requires_clean_provenance() -> None:
    text = MAKEFILE.read_text()
    start = text.index("docker-build-local-v030:")
    end = text.index("docker-sign:", start)
    block = text[start:end]

    assert "git status --porcelain --untracked-files=normal" in block
    assert "CUSTOS_EXPECTED_REVISION=$(SOURCE_REVISION)" in text


def test_only_the_release_input_build_requires_the_toolkit_identity() -> None:
    text = MAKEFILE.read_text()
    start = text.index("docker-build-release-local: dist-release")
    release = text[start : text.index("test-docker-release:", start)]
    source = text[text.index("docker-build: dist") : text.index("docker-sign:")]

    assert "--build-arg CUSTOS_RELEASE_BUILD=1" in release
    assert "CUSTOS_RELEASE_BUILD" not in source


@pytest.mark.parametrize("revision", [None, "", "a" * 40, "b" * 40])
def test_explicit_release_revision_requires_an_inspectable_matching_image(
    monkeypatch: pytest.MonkeyPatch, revision: str | None
) -> None:
    from tests import test_docker_runtime_contract as contract

    expected = "a" * 40
    monkeypatch.setattr(contract, "EXPECTED_REVISION", expected)
    monkeypatch.setattr(contract.shutil, "which", lambda _: "docker")
    monkeypatch.setattr(
        contract.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=int(revision is None), stdout=revision or ""
        ),
    )
    if revision == expected:
        contract._require_image()
    else:
        with pytest.raises(pytest.fail.Exception):
            contract._require_image()


def test_a_required_image_cannot_be_skipped_without_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests import test_docker_runtime_contract as contract

    monkeypatch.setattr(contract, "EXPECTED_REVISION", "a" * 40)
    monkeypatch.setattr(contract.shutil, "which", lambda _: None)
    with pytest.raises(pytest.fail.Exception, match="Docker is required"):
        contract._require_image()
