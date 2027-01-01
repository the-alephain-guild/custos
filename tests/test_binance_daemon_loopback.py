"""The loopback daemon must reopen the same admission on recovery."""

import json
import sys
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


@pytest.mark.skipif(sys.platform != "linux", reason="checks the running Linux platform")
def test_acceptance_names_the_running_architecture(tmp_path: Path):
    manifest = json.loads(
        (
            Path(__file__).resolve().parents[1]
            / "docs/authority/runner-fact-opening-release-golden-v1.json"
        ).read_bytes()
    )["capability_manifest"]
    manifest["runtime"]["engine_version"] = installed_engine_version()
    for recovering in (False, True):
        with pytest.MonkeyPatch.context() as patch:
            assert _image(tmp_path, manifest, patch, recovering, linux_cli=True).decision.accepted


@pytest.mark.asyncio
async def test_fact_observer_tolerates_a_fast_puback_without_hiding_conflicting_batches():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from tests.fixtures.binance_trading_loopback import signed_payloads

    first = SimpleNamespace(batch_id=uuid4(), payload=b"signed first")
    second = SimpleNamespace(batch_id=uuid4(), payload=b"signed second")
    queue = AsyncMock(return_value=[first, second])
    store = SimpleNamespace(_outbox=SimpleNamespace(pending=queue))
    observed = {first.batch_id: first.payload}
    assert await signed_payloads(store, None) == [first.payload, second.payload]
    assert await signed_payloads(store, observed) == [first.payload, second.payload]
    queue.return_value = [second]
    assert await signed_payloads(store, observed) == [first.payload, second.payload]
    queue.return_value = []
    assert await signed_payloads(store, observed) == [first.payload]
    queue.return_value = [first]
    with pytest.raises(AssertionError):
        await signed_payloads(store, {first.batch_id: b"different"})


def test_loopback_income_matches_the_execution_only_in_its_window():
    from decimal import Decimal

    from custos.engines.nautilus.binance_income_window import income_row
    from tests.fixtures.binance_trading_loopback import TradingLoopback

    market = TradingLoopback()
    try:
        path = "/fapi/v1/income"
        assert market._read(path, {}) == (200, [])
        market.trade = dict(id=901, time=11, commission="0.0240528", commissionAsset="USDT")
        assert market._read(path, {"endTime": "10"}) == (200, [])
        assert market._read(path, {"startTime": "12"}) == (200, [])
        status, (raw,) = market._read(path, {"startTime": "11", "endTime": "11"})
        assert status == 200
        fee = income_row(raw)
        assert fee.key == ("COMMISSION", 901) and fee.occurred_ms == 11
        assert fee.currency == "USDT" and fee.amount == Decimal("-0.0240528")
    finally:
        market._loop.close()
