"""The loopback daemon must reopen the same admission on recovery."""

import json
from pathlib import Path

import pytest

pytest.importorskip("nautilus_trader")
from tests.integration.binance_daemon_loopback import _image, installed_engine_version


def test_restart_reads_existing_admission_and_rejects_a_changed_list(tmp_path: Path) -> None:
    path = (
        Path(__file__).resolve().parents[1]
        / "docs/authority/runner-fact-opening-release-golden-v1.json"
    )
    manifest = json.loads(path.read_bytes())["capability_manifest"]
    manifest["runtime"]["engine_version"] = installed_engine_version()
    with pytest.MonkeyPatch.context() as patch:
        before = _image(tmp_path, manifest, patch, False)
    with pytest.MonkeyPatch.context() as patch:
        after = _image(tmp_path, manifest, patch, True)
    assert before.decision.accepted and after.decision.accepted
    assert before.decision.promotion_receipt_sha256 == after.decision.promotion_receipt_sha256
    assert before.trusted_root == after.trusted_root
    revocations = before.inputs.revocation_list
    assert revocations is not None
    revocations.write_bytes(revocations.read_bytes() + b" ")
    with (
        pytest.MonkeyPatch.context() as patch,
        pytest.raises(AssertionError, match="revocation_signature_invalid"),
    ):
        _image(tmp_path, manifest, patch, True)
