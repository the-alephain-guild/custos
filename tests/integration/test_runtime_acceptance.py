"""The whole matrix against a real image, opt-in because it needs Docker and an image.

The fixtures are made for this run, so the live scenario has no published strategy
release to offer. It has to fail for that reason: a run with local fixtures can
never become acceptable.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests._runtime_acceptance_fixtures import build
from tests.workflow_shape import ROOT

IMAGE = os.environ.get("CUSTOS_ACCEPTANCE_IMAGE", "")
pytestmark = pytest.mark.skipif(not IMAGE, reason="CUSTOS_ACCEPTANCE_IMAGE names no image")
REVISION_FILE = "/usr/local/share/custos/source-revision"


def test_the_image_passes_everything_but_the_live_gate(tmp_path: Path) -> None:
    digest = build(tmp_path / "layout")
    revision = subprocess.check_output(
        ["docker", "run", "--rm", "--entrypoint", "cat", IMAGE, REVISION_FILE], text=True
    ).strip()
    workflow = ROOT / ".github/workflows/accept-runtime-candidate.yml"
    broker = re.search(r"BROKER_IMAGE: (\S+)", workflow.read_text())
    assert broker is not None and re.fullmatch("[0-9a-f]{40}", revision)
    output = tmp_path / "result.json"
    done = subprocess.run(
        [
            *(sys.executable, "-m", "acceptance.runtime", "--image", IMAGE),
            *("--index-digest", "sha256:" + "7" * 64, "--source-revision", revision),
            *("--fixture-layout", str(tmp_path / "layout"), "--fixture-digest", digest),
            *("--broker-image", broker[1], "--run-id", "local"),
            *("--output", str(output), "--workers", "6"),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )
    assert output.exists(), done.stderr
    failures = {
        row["id"]: row["failure"]
        for row in json.loads(output.read_bytes())["scenarios"]
        if row["status"] != "passed"
    }
    assert list(failures) == ["live-needs-admission"], failures
    assert "stopped before the admission gate" in failures["live-needs-admission"]
    assert done.returncode == 1 and "not acceptable" in done.stderr
