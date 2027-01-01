"""An account trade absent from the local order book still belongs to venue evidence."""

from __future__ import annotations

import base64
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from structlog.testing import capture_logs

from custos.core.runner_fact import (
    RunnerFactEmitter,
    RunnerFactIdentity,
    RunnerFactOutbox,
    runner_fact_signing_preimage,
)
from custos.core.runner_fact_producer import RunnerFactEventBridge, RunnerFactProductionLoop
from tests.engines.nautilus.test_binance_ledger_economic_rows import _source
from tests.test_independent_venue_ledgers import sodex
from tests.test_strategy_signal_bridge import OrderFilled, _deployment

START = datetime(2026, 8, 13, 22, 26, tzinfo=UTC)
CLOSE = START + timedelta(minutes=3)
TRADE_MS = int(START.timestamp() * 1000) + 30_000
CLOSE_MS = int(CLOSE.timestamp() * 1000)


def binance_history(monkeypatch):
    source = _source()

    def read(path, query):
        if path == "/fapi/v3/account":
            return {
                "positions": [],
                "assets": [
                    {
                        "asset": "USDT",
                        "walletBalance": "1000",
                        "marginBalance": "1000",
                        "availableBalance": "1000",
                    }
                ],
            }
        if path in {"/fapi/v3/positionRisk", "/fapi/v1/income"}:
            return []
        assert path == "/fapi/v1/userTrades"
        assert query["symbol"] == "BTCUSDT"
        assert query["startTime"] <= TRADE_MS <= query["endTime"] < CLOSE_MS
        return [
            {
                "symbol": "BTCUSDT",
                "id": 9001,
                "orderId": 8001,
                "side": "SELL",
                "qty": "2",
                "price": "100.5",
                "commission": "0.1",
                "commissionAsset": "USDT",
                "time": TRADE_MS,
            }
        ]

    monkeypatch.setattr(type(source), "_server_time_ms", lambda self: CLOSE_MS)
    monkeypatch.setattr(type(source), "_signed_get", staticmethod(read))
    return source


def sodex_history(monkeypatch):
    source = sodex(perpetual=False)

    def read(path, query):
        if path.endswith("/state"):
            return {"user": "0x" + "a" * 40, "aid": 42}
        if path.endswith("/balances"):
            return {
                "blockHeight": 17,
                "blockTime": CLOSE_MS,
                "balances": [{"coin": "VUSDC", "total": "1000", "locked": "0"}],
            }
        if path == "/markets/tickers":
            return [{"symbol": "vBTC_vUSDC", "bidPx": "100", "askPx": "101"}]
        assert path.endswith("/trades")
        assert query["symbol"] == "vBTC_vUSDC"
        assert query["startTime"] <= TRADE_MS <= query["endTime"] < CLOSE_MS
        return [
            {
                "symbol": "vBTC_vUSDC",
                "tradeID": 9001,
                "orderID": 8001,
                "side": "sell",
                "quantity": "2",
                "price": "100.5",
                "fee": "0.1",
                "feeCoin": "VUSDC",
                "time": TRADE_MS,
            }
        ]

    monkeypatch.setattr(source._http, "get", read)
    return source


@pytest.mark.parametrize(
    ("source_factory", "venue", "connector", "currency", "instrument"),
    [
        (binance_history, "BINANCE", "binance_perpetual", "USDT", "BTCUSDT-PERP.BINANCE"),
        (sodex_history, "SODEX_SPOT", "sodex", "VUSDC", "vBTC_vUSDC.SODEX_SPOT"),
    ],
)
async def test_outside_trade_is_signed_only_as_venue_evidence(
    tmp_path: Path, monkeypatch, source_factory, venue, connector, currency, instrument
):
    source = source_factory(monkeypatch)
    deployment = replace(
        _deployment(),
        venue=venue,
        connector=connector,
        currency=currency,
        valuation_checkpoint_available=True,
    )
    key = Ed25519PrivateKey.generate()
    outbox = RunnerFactOutbox(tmp_path / "outside.sqlite3")
    emitter = RunnerFactEmitter(outbox, RunnerFactIdentity(key, "outside-test"), lambda: None)
    bridge = RunnerFactEventBridge(emitter=emitter, deployment=deployment)
    event = OrderFilled("outside-instance", trade_id="9001", last_qty="2")
    event.values.update(
        venue_order_id="8001",
        instrument_id=instrument,
        order_side="SELL",
        last_px="100.5",
        commission=f"0.1 {currency}",
        ts_event=TRADE_MS * 1_000_000,
    )
    with capture_logs() as logs:
        bridge._on_order_event(event)
    warnings = [row for row in logs if row["event"] == "runner_fact_fill_for_unowned_order_dropped"]
    assert len(warnings) == 1
    assert warnings[0]["log_level"] == "warning"
    assert warnings[0]["trade_id"] == "9001"
    assert not await outbox.pending(limit=10)

    class Host:
        def runner_fact_deployments(self):
            return (deployment,)

        async def runner_fact_venue_ledger(self, instance, start, end):
            assert (instance, start, end) == (deployment.deployment_instance_id, START, CLOSE)
            return await source.collect(start, end)

        async def runner_fact_cash_snapshot(self, instance, asset):
            assert (instance, asset) == (deployment.deployment_instance_id, "VUSDC")
            return "1000", [{"asset": asset, "quantity": "1000", "mark_price": "1"}]

        async def runner_fact_valuation_snapshot(self, instance, asset):
            assert (instance, asset) == (deployment.deployment_instance_id, "USDT")
            return "1000", []

    loop = RunnerFactProductionLoop(
        host=Host(), emitter=emitter, snapshot_interval_secs=1, period_secs=180, period_retry_secs=1
    )
    assert await loop._close_reconciliation_period(deployment, START, CLOSE)
    facts = []
    for pending in await outbox.pending(limit=10):
        batch = json.loads(pending.payload)
        key.public_key().verify(
            base64.urlsafe_b64decode(batch["signature"] + "=="), runner_fact_signing_preimage(batch)
        )
        assert batch["deployment_instance_id"] == deployment.deployment_instance_id
        facts.extend(batch["facts"])
    assert [fact["kind"] for fact in facts] == [
        "venue_ledger_snapshot_manifest",
        "venue_ledger_snapshot_chunk",
        "RunnerValuationCheckpointFact.v1",
        "reconciliation_period_closed",
    ]
    manifest, chunk, checkpoint, close = facts
    assert manifest["venue"] == venue
    assert manifest["source"] == "venue_api"
    assert manifest["completeness"]["fills_complete"] is True
    assert manifest["completeness"]["cash_flows_complete"] is False
    assert manifest["snapshot_id"] == chunk["snapshot_id"] == checkpoint["venue_snapshot_id"]
    assert close["venue_snapshots"] == [{"venue": venue, "snapshot_id": manifest["snapshot_id"]}]
    [trade] = chunk["fills"]
    assert (trade["venue_trade_id"], trade["venue_order_id"]) == ("9001", "8001")
    assert (trade["instrument"], trade["side"], trade["currency"]) == (instrument, "sell", currency)
    assert (trade["quantity"], trade["price"], trade["fee"]) == ("2", "100.5", "0.1")
    [fee] = chunk["fees"]
    assert (fee["kind"], fee["amount"], fee["currency"]) == ("commission", "0.1", currency)
    assert fee["fee_id"].endswith(":9001:commission")
