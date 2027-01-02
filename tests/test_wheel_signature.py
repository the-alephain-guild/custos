"""Plan 12 T3 contract: sigstore keyless wheel signing (FM1).

The signing itself needs a GitHub Actions OIDC token, so we cannot exercise
the real signing flow locally. This test is deliberately ``@pytest.mark.ci_only``
so it skips outside of CI. In CI, after ``sign-wheel.sh`` has run, the runner
wheel under ``dist/`` must have a matching ``.sigstore`` bundle and pass
``sigstore verify identity`` against the runner release workflow.

The two toolkit wheels beside it are the authorized rc's bytes (``make
dist-release``). The toolkit rc workflow signed them when it published the rc;
here they are checked against the rc receipt's digests instead, since the runner
workflow's identity is not the identity that signed them.

Two layers cover FM1:

- Layer 2 (this test): ``.sigstore`` bundle exists + ``sigstore verify``
  succeeds against the tag-driven cert-identity.
- Wheels are not published, so there is no post-publish layer for them;
  ``verify-release.sh`` re-verifies the published image instead.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from scripts.release_dist import verify_staged_toolkit

DIST = Path(__file__).resolve().parent.parent / "dist"
SIGN_SCRIPT = Path(__file__).resolve().parent.parent / ".github/workflows/scripts/sign-wheel.sh"
RUNNER_WHEELS = "custos_runner-*.whl"


def _require_release_identity() -> None:
    if os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL"):
        return
    if os.environ.get("GITHUB_ACTIONS") == "true":
        pytest.fail("release verification requires GitHub Actions OIDC")
    pytest.skip("sigstore keyless requires GitHub Actions OIDC")


def _release_certificate_ref(event_name: str, ref: str) -> str:
    if event_name == "workflow_dispatch":
        assert ref == "refs/heads/main", f"manual production ref is not main: {ref!r}"
    elif event_name == "push":
        assert ref.startswith("refs/tags/v"), f"stable release ref is not a v tag: {ref!r}"
    else:
        raise AssertionError(f"unsupported release trigger: {event_name!r}")
    return ref


@pytest.mark.parametrize(
    ("event_name", "ref"),
    (("workflow_dispatch", "refs/heads/main"), ("push", "refs/tags/v0.3.0")),
)
def test_release_certificate_ref_is_exact_for_each_supported_trigger(
    event_name: str, ref: str
) -> None:
    assert _release_certificate_ref(event_name, ref) == ref


@pytest.mark.parametrize(
    ("event_name", "ref"),
    (("workflow_dispatch", "refs/heads/feature"), ("push", "refs/heads/main")),
)
def test_release_certificate_ref_rejects_non_release_refs(event_name: str, ref: str) -> None:
    with pytest.raises(AssertionError):
        _release_certificate_ref(event_name, ref)


def test_signing_script_emits_bundle_evidence_not_a_detached_signature() -> None:
    source = SIGN_SCRIPT.read_text(encoding="utf-8")
    assert 'sigstore sign --bundle "${bundle}" "${whl}"' in source
    assert "--output-signature" not in source


def test_signing_script_signs_only_the_runner_wheel() -> None:
    source = SIGN_SCRIPT.read_text(encoding="utf-8")
    assert "wheels=(dist/custos_runner-*.whl)" in source
    assert "wheels=(dist/*.whl)" not in source


@pytest.mark.ci_only
def test_every_wheel_has_sigstore_bundle():
    _require_release_identity()
    if not DIST.exists():
        pytest.fail("dist/ directory missing; run `make dist` (or `uv build`) first")
    wheels = sorted(DIST.glob(RUNNER_WHEELS))
    assert len(wheels) == 1, f"expected one runner wheel under {DIST}; run `make dist-release`"
    for whl in wheels:
        bundle = whl.with_suffix(whl.suffix + ".sigstore")
        assert bundle.is_file() and not bundle.is_symlink() and bundle.stat().st_size > 0, (
            f"missing or invalid sigstore bundle for {whl.name}; "
            f"run `bash .github/workflows/scripts/sign-wheel.sh`"
        )


@pytest.mark.parametrize("damage", ["missing", "empty", "link", "directory"])
def test_rejects_invalid_signature_bundle(tmp_path, monkeypatch, damage):
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_URL", "https://example.invalid/")
    monkeypatch.setitem(globals(), "DIST", tmp_path)
    wheel = tmp_path / "custos_runner-example.whl"
    wheel.touch()
    bundle = wheel.with_suffix(".whl.sigstore")
    if damage == "empty":
        bundle.touch()
    elif damage == "link":
        target = tmp_path / "other"
        target.write_bytes(b"not a local bundle")
        bundle.symlink_to(target)
    elif damage == "directory":
        bundle.mkdir()
    with pytest.raises(AssertionError, match="invalid sigstore bundle"):
        test_every_wheel_has_sigstore_bundle()


@pytest.mark.ci_only
def test_sigstore_verify_passes_for_every_wheel():
    _require_release_identity()
    if shutil.which("sigstore") is None:
        pytest.fail("sigstore CLI not on PATH (install with `uv sync`)")
    wheels = sorted(DIST.glob(RUNNER_WHEELS))
    assert len(wheels) == 1, f"expected one runner wheel under {DIST}"
    # sigstore-python 3.x default: bundle written as `<artifact>.sigstore`; the
    # ``verify identity`` subcommand walks the sibling bundle by convention.
    # `cert-identity` and `cert-oidc-issuer` must be pinned so the verify
    # cannot pass on a mis-issued cert (Plan 12 FM8 key-rotation drift).
    ref = _release_certificate_ref(
        os.environ.get("GITHUB_EVENT_NAME", ""),
        os.environ.get("GITHUB_REF", ""),
    )
    repo = os.environ.get("GITHUB_REPOSITORY", "the-alephain-guild/custos")
    cert_identity = f"https://github.com/{repo}/.github/workflows/release.yml@{ref}"
    for whl in wheels:
        bundle = whl.with_suffix(whl.suffix + ".sigstore")
        proc = subprocess.run(
            [
                "sigstore",
                "verify",
                "identity",
                "--bundle",
                str(bundle),
                "--cert-identity",
                cert_identity,
                "--cert-oidc-issuer",
                "https://token.actions.githubusercontent.com",
                str(whl),
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert proc.returncode == 0, (
            f"sigstore verify failed for {whl.name}\nstdout={proc.stdout}\nstderr={proc.stderr}"
        )


@pytest.mark.ci_only
def test_the_toolkit_wheels_are_the_authorized_rc_bytes():
    _require_release_identity()
    verify_staged_toolkit(Path(__file__).resolve().parents[1], DIST)


@pytest.mark.parametrize(
    "verify",
    [
        test_every_wheel_has_sigstore_bundle,
        test_sigstore_verify_passes_for_every_wheel,
        test_the_toolkit_wheels_are_the_authorized_rc_bytes,
    ],
)
def test_release_job_missing_identity_fails_instead_of_skipping(monkeypatch, verify):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.delenv("ACTIONS_ID_TOKEN_REQUEST_URL", raising=False)
    try:
        with pytest.raises(pytest.fail.Exception, match="OIDC"):
            verify()
    except pytest.skip.Exception:
        pytest.fail("a release verifier was skipped")


def test_missing_verifier_fails_the_release_job(monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_URL", "https://example.invalid/")
    monkeypatch.setattr(shutil, "which", lambda _: None)
    try:
        with pytest.raises(pytest.fail.Exception, match="sigstore"):
            test_sigstore_verify_passes_for_every_wheel()
    except pytest.skip.Exception:
        pytest.fail("a missing verifier was skipped")
