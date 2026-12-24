"""A strategy release is published from the default branch of its repository.

These tests run the identity step as the workflow file has it, against a local
stand-in for the token service of GitHub Actions.
"""

from __future__ import annotations

import base64
import json
import subprocess
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[3] / ".github/workflows/publish-strategy-release.yml"
SIGNER = "the-alephain-guild/custos/.github/workflows/publish-strategy-release.yml@refs/tags/v9.9.9"
CLAIMS = {
    "ref": "refs/heads/main",
    "job_workflow_ref": SIGNER,
    "job_workflow_sha": "4" * 40,
}


def _jobs() -> dict[str, dict[str, Any]]:
    return yaml.load(WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["jobs"]


class _Tokens(BaseHTTPRequestHandler):
    server: _TokenServer

    def log_message(self, format: str, *args: object) -> None:
        del format, args

    def do_GET(self) -> None:  # noqa: N802
        payload = base64.urlsafe_b64encode(json.dumps(self.server.claims).encode()).rstrip(b"=")
        body = json.dumps({"value": f"header.{payload.decode()}.signature"}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _TokenServer(ThreadingHTTPServer):
    claims: dict[str, str]


@pytest.fixture
def tokens() -> Iterator[_TokenServer]:
    server = _TokenServer(("127.0.0.1", 0), _Tokens)
    server.claims = dict(CLAIMS)
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    yield server
    server.shutdown()
    thread.join()
    server.server_close()


def _run(
    tokens: _TokenServer, tmp_path: Path, default_branch: str | None
) -> tuple[subprocess.CompletedProcess[str], str]:
    (step,) = _jobs()["identity"]["steps"]
    output = tmp_path / "output"
    output.touch()
    environment = {
        "ACTIONS_ID_TOKEN_REQUEST_URL": f"http://127.0.0.1:{tokens.server_port}/token?v=1",
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "request-token",
        "GITHUB_OUTPUT": str(output),
    }
    if default_branch is not None:
        environment["DEFAULT_BRANCH"] = default_branch
    done = subprocess.run(
        [sys.executable, "-I", "-c", step["run"]],
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return done, output.read_text(encoding="utf-8")


@pytest.mark.parametrize("branch", ["main", "trunk", "release/current"])
def test_a_run_from_the_default_branch_names_the_signer(
    tokens: _TokenServer, tmp_path: Path, branch: str
) -> None:
    tokens.claims["ref"] = f"refs/heads/{branch}"

    done, output = _run(tokens, tmp_path, branch)

    assert done.returncode == 0, done.stderr
    assert output.splitlines() == [
        f"workflow-identity=https://github.com/{SIGNER}",
        "publisher-repository=the-alephain-guild/custos",
        f"publisher-sha={'4' * 40}",
    ]


@pytest.mark.parametrize(
    ("ref", "default_branch"),
    [
        ("refs/heads/feature", "main"),
        ("refs/heads/main", "trunk"),
        ("refs/heads/main/feature", "main"),
        ("refs/heads/feature/main", "main"),
        ("refs/heads/Main", "main"),
        ("refs/tags/main", "main"),
        ("refs/tags/v1.0.0", "main"),
        ("refs/pull/7/merge", "main"),
        ("main", "main"),
        ("", "main"),
        ("refs/heads/", ""),
        ("refs/heads/main", ""),
        ("refs/heads/main", None),
        (None, "main"),
    ],
)
def test_any_other_run_stops_before_it_names_a_signer(
    tokens: _TokenServer, tmp_path: Path, ref: str | None, default_branch: str | None
) -> None:
    del tokens.claims["ref"]
    if ref is not None:
        tokens.claims["ref"] = ref

    done, output = _run(tokens, tmp_path, default_branch)

    assert done.returncode != 0
    assert output == ""


def test_the_refusal_says_where_to_start_the_run(tokens: _TokenServer, tmp_path: Path) -> None:
    tokens.claims["ref"] = "refs/heads/feature"

    done, _ = _run(tokens, tmp_path, "main")

    assert done.stderr.strip() == (
        "a strategy release is published from refs/heads/main; "
        "this run was started from refs/heads/feature"
    )


def test_the_default_branch_comes_from_the_event_and_from_no_input() -> None:
    (step,) = _jobs()["identity"]["steps"]

    assert step["env"] == {"DEFAULT_BRANCH": "${{ github.event.repository.default_branch }}"}
    assert "${{" not in step["run"]


def test_nothing_is_built_or_signed_when_the_identity_job_stops() -> None:
    jobs = _jobs()

    assert jobs["candidate"]["needs"] == "identity"
    assert jobs["publish"]["needs"] == ["identity", "candidate"]
    assert set(jobs) == {"identity", "candidate", "publish"}
    # A condition such as always() would let a job run after a failed one.
    for job in jobs.values():
        for part in (job, *job["steps"]):
            assert "if" not in part
            assert "continue-on-error" not in part
