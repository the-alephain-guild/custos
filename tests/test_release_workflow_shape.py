"""Sole production V1 release workflow contract."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import yaml

from custos.cli.subcommands import _build_parser
from tests.test_main_ancestry import commit, git

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"
MAKEFILE = ROOT / "Makefile"
DOCKERFILE = ROOT / "Dockerfile"
SIGNED_RELEASE_CHAIN = ROOT / "docs-site" / "docs" / "05-trust-model" / "signed-release-chain.md"
EXPECTED_JOBS = ("build-docker", "verify-release", "release-notes")


def _read() -> str:
    return WORKFLOW.read_text()


def _top_level_subcommands() -> list[str]:
    parser = _build_parser()
    actions = [
        action for action in parser._actions if isinstance(action, argparse._SubParsersAction)
    ]
    return sorted(actions[0].choices)


def test_workflow_file_exists() -> None:
    assert WORKFLOW.is_file()


def test_workflow_permissions_cover_ghcr_and_keyless_signing() -> None:
    text = _read()
    assert "\npermissions:\n" in text
    assert "contents: read" in text
    assert "packages: write" in text
    assert "id-token: write" in text


def test_workflow_has_only_the_current_release_jobs() -> None:
    text = _read()
    jobs_section = text.split("\njobs:\n", 1)[1]
    jobs = re.findall(r"^  ([a-z][a-z0-9-]+):\n", jobs_section, flags=re.MULTILINE)
    assert tuple(jobs) == EXPECTED_JOBS


def test_stable_tag_and_manual_production_sources_are_explicit() -> None:
    text = _read()
    assert "v[0-9]+.[0-9]+.[0-9]+" in text
    assert "release_id:" in text
    assert "required: true" in text
    assert "manual production publication must use main" in text
    assert "- 'v*'" not in text and '- "v*"' not in text


def test_every_action_is_commit_pinned() -> None:
    uses = re.findall(r"^\s+-?\s*uses:\s*([^\s#]+)", _read(), flags=re.MULTILINE)
    assert uses
    assert all(re.search(r"@[0-9a-f]{40}$", value) for value in uses)


def test_production_gate_checks_out_history_for_extraction_baseline() -> None:
    text = _read()
    checkout = text.index("Check out exact source")
    history = text.index("fetch-depth: 0", checkout)
    extraction = text.index("scripts/check-toolkit-extraction.py", history)
    assert checkout < history < extraction


def test_release_source_is_checked_on_every_trigger_before_any_build() -> None:
    workflow = yaml.load(_read(), Loader=yaml.BaseLoader)
    assert set(workflow["on"]) == {"push", "workflow_dispatch"}
    assert workflow["on"]["push"]["tags"] == ["v[0-9]+.[0-9]+.[0-9]+"]
    job = workflow["jobs"]["build-docker"]
    steps = job["steps"]
    assert [step["name"] for step in steps[:3]] == [
        "Validate source and immutable discovery tag",
        "Check out exact source",
        "Check release source against main",
    ]
    checkout, check = steps[1:3]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"]["fetch-depth"] == "0"
    assert set(check) == {"name", "shell", "run"}
    assert check["shell"] == "bash"
    assert "continue-on-error" not in job
    assert "if" not in job
    assert "main_ancestry" not in _read().split("receipt = {", 1)[1].split("receipt_path", 1)[0]
    run = check["run"]
    assert run.startswith("set -euo pipefail\n")
    main = 'git -C "$GITHUB_WORKSPACE" fetch --no-tags origin refs/heads/main:refs/remotes/origin/main || exit 2'
    tag = 'git -C "$GITHUB_WORKSPACE" fetch --no-tags origin "refs/tags/$GITHUB_REF_NAME:refs/tags/$GITHUB_REF_NAME" || exit 2'
    assert run.index(main) < run.index("push)") < run.index(tag) < run.index("workflow_dispatch)")
    assert run.strip().endswith(
        'python3 scripts/check_main_ancestry.py --source-revision "$GITHUB_SHA" --source-ref "$GITHUB_REF" --check-head'
    )


def test_release_step_uses_fresh_history_for_manual_and_tag_builds(tmp_path: Path) -> None:
    workflow = yaml.load(_read(), Loader=yaml.BaseLoader)
    step = workflow["jobs"]["build-docker"]["steps"][2]
    assert step["name"] == "Check release source against main"
    origin = tmp_path / "origin"
    checkout = tmp_path / "release checkout"
    origin.mkdir()
    git(origin, "init", "--quiet", "--initial-branch=main")
    git(origin, "config", "user.name", "Workflow Fixture")
    git(origin, "config", "user.email", "workflow@example.invalid")
    scripts = origin / "scripts"
    scripts.mkdir()
    shutil.copyfile(ROOT / "scripts/check_main_ancestry.py", scripts / "check_main_ancestry.py")
    assert git(origin, "status", "--short") == "?? scripts/"
    git(origin, "add", "--", "scripts/check_main_ancestry.py")
    git(origin, "commit", "--quiet", "-m", "initial", "--", "scripts/check_main_ancestry.py")
    baseline = git(origin, "rev-parse", "HEAD")
    git(tmp_path, "clone", "--quiet", "--no-tags", str(origin), str(checkout))
    released = commit(origin, "release commit")
    git(origin, "tag", "-a", "-m", "release", "v1.2.3", released)
    assert not git(origin, "status", "--short")
    git(origin, "switch", "--quiet", "-c", "topic", baseline)
    side = commit(origin, "side branch")
    git(origin, "tag", "v1.2.4", side)
    git(checkout, "fetch", "--quiet", "--no-tags", "origin", "refs/heads/topic")
    assert git(checkout, "rev-parse", "refs/remotes/origin/main") == baseline
    assert not git(checkout, "status", "--short")
    git(checkout, "switch", "--quiet", "--detach", "FETCH_HEAD")

    def execute(event: str, ref: str, source: str) -> int:
        result = subprocess.run(
            ["bash", "-c", step["run"]],
            cwd=checkout,
            env={
                "PATH": os.environ["PATH"],
                "GIT_ALLOW_PROTOCOL": "file",
                "GITHUB_WORKSPACE": str(checkout),
                "GITHUB_EVENT_NAME": event,
                "GITHUB_REF": ref,
                "GITHUB_REF_NAME": ref.rsplit("/", 1)[1],
                "GITHUB_SHA": source,
            },
            capture_output=True,
            text=True,
            check=False,
        )
        return result.returncode

    assert execute("push", "refs/tags/v1.2.4", side) == 2
    assert git(checkout, "rev-parse", "refs/remotes/origin/main") == released
    assert git(checkout, "rev-parse", "refs/tags/v1.2.4") == side
    assert execute("workflow_dispatch", "refs/heads/main", side) == 2
    assert execute("workflow_dispatch", "refs/heads/main", released) == 2
    assert not git(checkout, "status", "--short")
    git(checkout, "switch", "--quiet", "--detach", released)
    assert execute("workflow_dispatch", "refs/heads/main", released) == 0
    assert execute("push", "refs/tags/v1.2.3", released) == 0
    assert execute("push", "refs/tags/v1.2.4", released) == 2
    assert execute("push", "refs/tags/v1.2.5", released) == 2
    assert execute("workflow_dispatch", "refs/tags/v1.2.3", released) == 2
    assert execute("push", "refs/heads/main", released) == 2


def test_runtime_is_fully_tested_before_wheels_and_image_publication() -> None:
    text = _read()
    install = text.index("--package custos-runner --extra dev --extra nautilus")
    runtime_lock = text.index("make check-runtime-lock", install)
    all_tests = text.index('uv run --extra nautilus pytest tests/ -m "not ci_only"', runtime_lock)
    contract_vectors = text.index("scripts/generate_contract_conformance.py --check", all_tests)
    contract_revisions = text.index("scripts/generate_contract_revisions.py --check", all_tests)
    authority = text.index("scripts/check-authority-docs.py", all_tests)
    assert all_tests < contract_vectors < contract_revisions < authority
    release_pin = text.index("scripts/check-toolkit-release-pin.py --release", authority)
    wheel = text.index("make dist-release", release_pin)
    wheel_signature = text.index(".github/workflows/scripts/sign-wheel.sh")
    signature_tests = text.index("pytest tests/test_wheel_signature.py", wheel_signature)
    identity = text.index('test -n "${ACTIONS_ID_TOKEN_REQUEST_URL:-}"')
    recheck = text.index("sha256sum --strict --check dist/SHA256SUMS")
    upload = text.index("Upload exact signed Python artifacts")
    assert wheel < identity < wheel_signature < signature_tests < recheck < upload
    image = text.index("docker/build-push-action@")
    assert (
        install
        < runtime_lock
        < all_tests
        < authority
        < release_pin
        < wheel
        < wheel_signature
        < signature_tests
        < image
    )


def test_source_date_epoch_is_integer_git_seconds() -> None:
    text = _read()
    assert 'SOURCE_DATE_EPOCH="$(git log -1 --format=%ct)"' in text
    assert not re.search(r"SOURCE_DATE_EPOCH:\\s*\\$\\{\\{", text)


def test_image_is_multi_platform_with_sbom_and_provenance() -> None:
    text = _read()
    assert "docker/setup-qemu-action@c7c53464625b32c7a7e944ae62b3e17d2b600130" in text
    assert "platforms: linux/amd64,linux/arm64" in text
    assert "provenance: mode=max" in text
    assert "sbom: true" in text
    assert "docker image inspect --platform" not in text


def test_the_image_build_is_marked_as_a_release_build() -> None:
    """Marked, the build fails without the toolkit authority file instead of skipping it."""

    text = _read()
    start = text.index("- name: Build and push exact multi-platform image")
    step = text[start : text.index("- name:", start + 1)]
    build_args = step[step.index("build-args: |") : step.index("labels: |")]
    assert "CUSTOS_RELEASE_BUILD=1" in build_args


def test_exact_digest_runtime_gate_precedes_signature() -> None:
    text = _read()
    build = text.index("Build and push exact multi-platform image")
    digest = text.index("CUSTOS_TEST_IMAGE:", build)
    runtime = text.index("make verify-runtime-existing", digest)
    local_cleanup = text.index('docker image rm "${CUSTOS_TEST_IMAGE}"', runtime)
    arm64_pull = text.index("docker pull --platform linux/arm64", local_cleanup)
    sign = text.index("cosign sign --yes", runtime)
    assert build < digest < runtime < local_cleanup < arm64_pull < sign


def test_exact_digest_gate_requires_the_toolkit_identity_on_both_platforms() -> None:
    """Unset, the identity tests skip, so the gate would pass an image without one."""

    text = _read()
    start = text.index("- name: Gate the exact candidate digest")
    step = text[start : text.index("- name:", start + 1)]
    env = step[: step.index("run: |")]
    assert 'CUSTOS_EXPECT_TOOLKIT_IDENTITY: "1"' in env
    identity = "/usr/local/share/custos/toolkit-identity.json"
    amd64 = step.index(f"{identity} > toolkit-identity-amd64.json")
    arm64_pull = step.index("docker pull --platform linux/arm64")
    arm64 = step.index(f"{identity} | cmp - toolkit-identity-amd64.json")
    assert step.index("make verify-runtime-existing") < amd64 < arm64_pull < arm64


def test_uncertain_tag_lookup_cannot_reach_the_image_push() -> None:
    steps = yaml.load(_read(), Loader=yaml.BaseLoader)["jobs"]["build-docker"]["steps"]
    push = next(i for i, step in enumerate(steps) if step.get("id") == "push")
    check = steps[push - 1]
    assert check["name"] == "Reject an existing discovery tag"
    # Both the old inspect command and the registry client can fail before
    # establishing whether the tag exists. The shell must propagate that failure.
    result = subprocess.run(
        ["bash", "-c", "docker() { return 1; }\npython3() { return 2; }\n" + check["run"]],
        env={"IMAGE_NAME": "ghcr.io/the-alephain-guild/custos", "IMAGE_TAG": "v0.9.0"},
        capture_output=True,
    )
    assert result.returncode != 0
    assert set(check) == {"name", "shell", "run", "env"}
    assert check["env"] == {"REGISTRY_TOKEN": "${{ secrets.GITHUB_TOKEN }}"}
    assert check["run"].strip() == (
        "set -euo pipefail\n"
        'python3 scripts/runtime_candidate_observe.py unused-tag --image "$IMAGE_NAME" --tag "$IMAGE_TAG"'
    )
    assert steps[push]["with"]["tags"] == "${{ env.IMAGE_NAME }}:${{ env.IMAGE_TAG }}"


def test_discovery_tags_are_immutable_but_never_runtime_authority() -> None:
    text = _read()
    assert "scripts/runtime_candidate_observe.py unused-tag" in text
    assert ":latest" not in text
    assert "imagetools create" not in text
    assert "IMAGE_REF: ${{ env.IMAGE_NAME }}@${{ needs.build-docker.outputs.digest }}" in text


def test_owner_receipt_is_exact_and_machine_parseable() -> None:
    text = _read()
    for fragment in (
        '"receipt_id": "CUSTOS-V1-TEAM-IMAGE-PUBLICATION-V1"',
        '"status": "IMAGE_PUBLISHED_ATTESTED"',
        '"image_key": "custos"',
        '"platforms": ["linux/amd64", "linux/arm64"]',
        '"workflow_file": os.environ["WORKFLOW_FILE"]',
        '"cosign_version": os.environ["COSIGN_VERSION"]',
        '"production_ready": False',
        '"provenance"',
        '"sbom"',
        '"sigstore-bundle"',
        '"sigstore-signature-verification"',
    ):
        assert fragment in text


def test_sigstore_verification_binds_workflow_identity() -> None:
    text = _read()
    for fragment in (
        "--certificate-identity",
        "--certificate-oidc-issuer",
        "--certificate-github-workflow-repository",
        "--certificate-github-workflow-ref",
        "--certificate-github-workflow-sha",
        "--certificate-github-workflow-name",
        "--certificate-github-workflow-trigger",
    ):
        assert fragment in text


def test_published_runtime_probes_every_real_cli_command() -> None:
    jobs = yaml.load(_read(), Loader=yaml.BaseLoader)["jobs"]
    for job, name in (
        ("build-docker", "Gate the exact candidate digest"),
        ("verify-release", "Verify exact image identity and runtime surface"),
    ):
        (step,) = (step for step in jobs[job]["steps"] if step["name"] == name)
        run = step["run"]
        (commands,) = re.findall(r"(?m)^ *for command in ([a-z0-9 -]+); do$", run)
        assert sorted(commands.split()) == _top_level_subcommands(), name
        assert '"$command" --help' in run
        assert "platform-storage check --help" in run
        assert "platform-storage publications --help" in run
        subprocess.run(["bash", "-n"], input=run, text=True, check=True)
        (revision_check,) = (
            line.strip() for line in run.splitlines() if "org.opencontainers.image.revision" in line
        )
        assert revision_check.startswith('test "$(docker image inspect ')
        assert revision_check.endswith(')" = "$GITHUB_SHA"')
        assert run.index(revision_check) < run.index("for command in")
        if job == "build-docker":
            assert step["env"]["CUSTOS_EXPECTED_REVISION"] == "${{ github.sha }}"


def test_dockerfile_uses_locked_inputs_and_one_production_state_root() -> None:
    text = DOCKERFILE.read_text()
    assert "docker/runtime-requirements.lock" in text
    assert "--require-hashes" in text
    assert "--no-deps" in text
    assert 'CMD ["start", "--production-state-root", "/home/custos/.arx"]' in text


def test_verify_runtime_target_gates_the_image_contract() -> None:
    assert "verify-runtime: test-docker" in MAKEFILE.read_text()


def test_every_makefile_test_path_exists() -> None:
    text = MAKEFILE.read_text()
    # Match the whole path, so scripts/tests/x.py is checked as itself, not as tests/x.py.
    referenced = set(re.findall(r"(?<![\w/.-])((?:[\w.-]+/)*tests/[\w/]+\.py)", text))
    missing = sorted(path for path in referenced if not (ROOT / path).exists())
    assert referenced
    assert not missing


def test_release_identity_prevention_is_documented() -> None:
    # The guarantee an auditor relies on is stated where an auditor reads it.
    published = " ".join(SIGNED_RELEASE_CHAIN.read_text(encoding="utf-8").split())
    assert "same image digest that passed the full runtime gate" in published
    assert "does not rebuild between the gate and the stable tag" in published
    assert "SOURCE_DATE_EPOCH" in published


def _step_script(job: str, step_name: str) -> str:
    import yaml

    workflow = yaml.safe_load(WORKFLOW.read_text())
    (step,) = [s for s in workflow["jobs"][job]["steps"] if s.get("name") == step_name]
    return step["run"]


def test_release_notes_are_the_changelog_entry_for_the_tagged_version(tmp_path: Path) -> None:
    # Run the workflow's own extraction, not a copy of it: a version in square
    # brackets is a character class to awk, and a script that matched nothing
    # would publish no notes or stop the release after the image was out.
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    (tmp_path / "CHANGELOG.md").write_text((ROOT / "CHANGELOG.md").read_text())

    subprocess.run(
        ["bash", "-c", _step_script("release-notes", "Extract exact CHANGELOG section")],
        cwd=tmp_path,
        env={"GITHUB_REF_NAME": f"v{version}", "PATH": "/usr/bin:/bin"},
        check=True,
    )

    notes = (tmp_path / "release-notes.md").read_text()
    changelog = (ROOT / "CHANGELOG.md").read_text()
    entry = changelog.split(f"## [{version}]", 1)[1].split("\n## [", 1)[0]
    assert notes.strip() == entry.split("\n", 1)[1].strip()


def test_release_notes_follow_the_verified_image() -> None:
    import yaml

    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]

    assert jobs["release-notes"]["needs"] == ["verify-release"]


def test_nothing_is_published_to_pypi() -> None:
    # Releases ship on GitHub only: the signed image on GHCR and the release
    # notes. A PyPI job would publish on every tag push once a trusted
    # publisher exists, and a PyPI version cannot be withdrawn and reused.
    import yaml

    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]

    for name, job in jobs.items():
        environment = job.get("environment") or {}
        if isinstance(environment, dict):
            environment = environment.get("name", "")
        assert "pypi" not in str(environment).lower(), name
        for step in job.get("steps", []):
            assert "pypi-publish" not in str(step.get("uses", "")), name
            assert "twine upload" not in str(step.get("run", "")), name
            assert "uv publish" not in str(step.get("run", "")), name
