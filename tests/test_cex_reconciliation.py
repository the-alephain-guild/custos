from __future__ import annotations

import signal
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from custos.core.execution_history import ExecutionHistoryRun
from custos.core.runner_fact_producer import VenueLedgerEvidence
from custos.engines.nautilus.external_target_flat_observation import VenueFlatObservation

BASE = datetime(2026, 12, 7, tzinfo=UTC)


class Venue:
    recovery_connector = "binance_perpetual"
    recovery_mode = "testnet"
    recovery_credential = "d" * 64

    def __init__(self):
        self.observed = BASE + timedelta(seconds=2)
        self.orders = {}
        self.fills = []
        self.connected = True

    async def observe_recovery_flat(self, *, connector, pair):
        if not self.connected:
            raise ConnectionError("fixture disconnected")
        return VenueFlatObservation("venue_api", connector, pair, self.observed, True, True, 0, 0)

    async def collect(self, start, cutoff):
        return VenueLedgerEvidence(
            venue="BINANCE",
            source="venue_api",
            watermark="fixture-window",
            coverage_from=start,
            observed_through=cutoff,
            completeness={
                "balances_complete": True,
                "positions_complete": True,
                "fills_complete": True,
                "fees_complete": True,
                "cash_flows_complete": False,
            },
            balances=[],
            positions=[],
            fills=self.fills,
            fees=[],
        )

    async def recovery_order(self, pair, client_order_id):
        return self.orders.get(client_order_id)


def bound(tmp_path):
    from custos.engines.nautilus.cex_recovery import CexRecoveryScope, CexRecoveryStore

    run = ExecutionHistoryRun(
        uuid4(),
        "testnet",
        "operator_permit",
        "a" * 64,
        "binance_perpetual",
        "b" * 64,
        "c" * 64,
    )
    scope = CexRecoveryScope("binance_perpetual", "testnet", "BTC-USDT", "d" * 64)
    return CexRecoveryStore.initialize(
        tmp_path / "cex.sqlite3",
        scope=scope,
        run=run,
        authorization_digest="e" * 64,
        authorization_epoch=1,
        coverage_from=BASE,
    )


def completed_orders(source):
    from custos.engines.nautilus.cex_recovery import CexTerminalOrder

    for client, side in (("open1", "buy"), ("close1", "sell")):
        at = BASE + timedelta(seconds=3)
        source.orders[client] = CexTerminalOrder(client, client + "venue", Decimal("1"), at)
        source.fills.append(
            {
                "venue_trade_id": client + "fill",
                "venue_order_id": client + "venue",
                "instrument": "BTCUSDT-PERP.BINANCE",
                "side": side,
                "quantity": "1",
                "price": "10",
                "fee": "0",
                "currency": "USDT",
                "occurred_at": at.isoformat(),
            }
        )
    source.observed = BASE + timedelta(seconds=4)


async def armed(tmp_path):
    from custos.engines.nautilus.cex_recovery import reconcile_cex

    store = bound(tmp_path)
    source = Venue()
    await reconcile_cex(store, source, now=lambda: source.observed)
    for client in ("open1", "close1"):
        assert store.arm_intent(client, source.observed)
    return store, source


@pytest.mark.asyncio
async def test_disconnect_then_reopen_reconciles_exact_terminal_quantity_once(tmp_path):
    from custos.engines.nautilus.cex_recovery import (
        CexRecoveryStore,
        reconcile_cex,
    )

    store, source = await armed(tmp_path)
    source.connected = False
    with pytest.raises(ConnectionError):
        await reconcile_cex(store, source, now=lambda: source.observed)
    assert store.status().pending_orders == 2
    assert not store.status().execution_reconciled
    assert store.status().covered_through == BASE + timedelta(seconds=2)
    reopened = CexRecoveryStore.open(store.path, scope=store.scope, expected=store.identity())
    source.connected = True
    completed_orders(source)
    source.fills.append(dict(source.fills[0]))
    result = await reconcile_cex(reopened, source, now=lambda: source.observed)
    assert result.execution_reconciled and not result.venue_reported_cash_flows_complete
    assert result.pending_orders == 0
    history = reopened.history()
    assert [event.kind for event in history.events].count("execution_fill") == 2
    assert not reopened.arm_intent("open1", BASE + timedelta(seconds=2))


@pytest.mark.asyncio
async def test_venue_millisecond_includes_arm_time_and_excludes_an_earlier_fill(tmp_path):
    from custos.engines.nautilus.cex_recovery import CexRecoveryError, reconcile_cex

    store = bound(tmp_path)
    source = Venue()
    await reconcile_cex(store, source, now=lambda: source.observed)
    completed_orders(source)
    terminal_at = source.orders["open1"].updated_at
    for client in source.orders:
        assert store.arm_intent(client, terminal_at + timedelta(microseconds=500))
    source.fills[0]["occurred_at"] = (terminal_at - timedelta(milliseconds=1)).isoformat()
    with pytest.raises(CexRecoveryError, match="recovery interval"):
        await reconcile_cex(store, source, now=lambda: source.observed)
    source.fills[0]["occurred_at"] = terminal_at.isoformat()
    assert (await reconcile_cex(store, source, now=lambda: source.observed)).execution_reconciled


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault,reason",
    [
        ("unknown_order", "terminal evidence"),
        ("partial_fill_history", "terminal quantities"),
        ("late_order", "terminal evidence"),
        ("late_fill", "recovery interval"),
        ("wrong_key", "registered scope"),
        ("stale_snapshot", "fresh flat"),
        ("expired_history", "history retention"),
        ("gap", "incomplete"),
        ("superseded", "superseded"),
    ],
)
async def test_incomplete_or_stale_evidence_never_advances_cursor(tmp_path, fault, reason):
    from custos.engines.nautilus.cex_recovery import CexRecoveryError, reconcile_cex

    store, source = await armed(tmp_path)
    completed_orders(source)
    now = source.observed
    if fault == "unknown_order":
        del source.orders["open1"]
    elif fault == "partial_fill_history":
        source.fills = []
    elif fault == "late_order":
        source.orders["open1"] = replace(source.orders["open1"], updated_at=now)
    elif fault == "late_fill":
        source.fills[0]["occurred_at"] = (now - timedelta(milliseconds=500)).isoformat()
    elif fault == "wrong_key":
        source.recovery_credential = "f" * 64
    elif fault == "stale_snapshot":
        now += timedelta(seconds=31)
    elif fault == "expired_history":
        source.observed = now = now + timedelta(days=91)
    else:
        collect = source.collect

        async def interrupt(start, cutoff):
            result = await collect(start, cutoff)
            if fault == "superseded":
                store._begin()
                return result
            return replace(result, completeness={**result.completeness, "fills_complete": False})

        source.collect = interrupt
    with pytest.raises(CexRecoveryError, match=reason):
        await reconcile_cex(store, source, now=lambda: now)
    status = store.status()
    assert not status.execution_reconciled and status.pending_orders == 2
    assert status.covered_through == BASE + timedelta(seconds=2)
    assert all(event.kind != "execution_fill" for event in store.history().events)


@pytest.mark.asyncio
async def test_restore_older_sqlite_with_same_identity_is_rejected(tmp_path):
    from custos.engines.nautilus.cex_recovery import (
        CexRecoveryError,
        CexRecoveryStore,
        reconcile_cex,
    )

    store = bound(tmp_path)
    source = Venue()
    await reconcile_cex(store, source, now=lambda: source.observed)
    backup = tmp_path / "backup.sqlite3"
    with closing(sqlite3.connect(store.path)) as current, closing(sqlite3.connect(backup)) as copy:
        current.backup(copy)
    store.arm_intent("open1", source.observed)
    with pytest.raises(CexRecoveryError, match="covered revision differs"):
        CexRecoveryStore.open(backup, scope=store.scope, expected=store.identity())


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["before_commit", "after_commit"])
async def test_sigkill_at_recovery_commit_preserves_exactly_once_facts(tmp_path, phase):
    from custos.engines.nautilus.cex_recovery import CexRecoveryStore, reconcile_cex

    store, source = await armed(tmp_path)
    pinned = store.identity()
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            """
import asyncio, os, signal, sys
from pathlib import Path
from uuid import UUID
from custos.core.local_runtime_state import RuntimeStoreIdentity
from custos.engines.nautilus import cex_recovery as recovery
from tests.test_cex_reconciliation import Venue, completed_orders

source = Venue()
completed_orders(source)
scope = recovery.CexRecoveryScope(source.recovery_connector, source.recovery_mode, 'BTC-USDT', source.recovery_credential)
store = recovery.CexRecoveryStore.open(Path(sys.argv[1]), scope=scope, expected=RuntimeStoreIdentity(UUID(sys.argv[2]), int(sys.argv[3])))
original = recovery._append
def cut(connection, row, kind, key, payload, stamp):
    original(connection, row, kind, key, payload, stamp)
    if kind == 'execution_fill':
        os.kill(os.getpid(), signal.SIGKILL)
if sys.argv[4] == "before_commit":
    recovery._append = cut
asyncio.run(recovery.reconcile_cex(store, source, now=lambda: source.observed))
os.kill(os.getpid(), signal.SIGKILL)
""",
            str(store.path),
            str(pinned.store_id),
            str(pinned.sequence),
            phase,
        ],
        capture_output=True,
        timeout=20,
    )
    assert result.returncode == -signal.SIGKILL, result.stderr.decode()
    reopened = CexRecoveryStore.open(store.path, scope=store.scope, expected=pinned)
    status = reopened.status()
    if phase == "before_commit":
        assert not status.execution_reconciled and status.pending_orders == 2
        assert status.covered_through == BASE + timedelta(seconds=2)
        assert all(event.kind != "execution_fill" for event in reopened.history().events)
        completed_orders(source)
    else:
        assert status.execution_reconciled and status.pending_orders == 0
        assert status.covered_through == BASE + timedelta(seconds=4)
        source.observed = BASE + timedelta(seconds=5)
    assert (await reconcile_cex(reopened, source, now=lambda: source.observed)).execution_reconciled
    assert [event.kind for event in reopened.history().events].count("execution_fill") == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("connector", ["okx_perpetual", "binance_perpetual"])
async def test_read_only_venue_adapters_reconcile_a_lost_execution_stream(
    tmp_path, monkeypatch, connector
):
    from custos.engines.nautilus.binance_ledger import BinanceVenueLedgerSource
    from custos.engines.nautilus.cex_recovery import (
        CexRecoveryError,
        CexRecoveryScope,
        CexRecoveryStore,
        reconcile_cex,
    )
    from custos.engines.nautilus.ledger_http import ExactVenueResponse
    from custos.engines.nautilus.okx_ledger import OkxVenueLedgerSource

    base = datetime.now(UTC).replace(microsecond=0) - timedelta(seconds=10)
    fill_at = base + timedelta(seconds=3)
    clock = base + timedelta(seconds=2)
    stamp = int(fill_at.timestamp() * 1000)
    requests = []
    opening_id = "open1" if connector == "okx_perpetual" else "run1/open1"
    orders = {opening_id: ("11", "buy"), "close1": ("12", "sell")}

    def okx_get(self, path, query, **kwargs):
        requests.append((path, query))
        if path.endswith("/config"):
            return [{"uid": "10", "mainUid": "10", "perm": "read_only", "posMode": "net_mode"}]
        if path.endswith("/time"):
            return [{"ts": str(int(clock.timestamp() * 1000))}]
        if path.endswith("/balance"):
            return [{"details": [{"ccy": "USDT", "cashBal": "100", "availBal": "90"}]}]
        if path.endswith("/instruments"):
            return [
                {
                    "instId": "BTC-USDT-SWAP",
                    "ctType": "linear",
                    "ctValCcy": "BTC",
                    "ctVal": "0.01",
                    "ctMult": "1",
                }
            ]
        if path == "/api/v5/trade/order":
            order_id, _ = orders[query["clOrdId"]]
            return [
                {
                    "instId": query["instId"],
                    "clOrdId": query["clOrdId"],
                    "ordId": order_id,
                    "state": "filled",
                    "accFillSz": "3",
                    "uTime": str(stamp),
                }
            ]
        if path.endswith("/fills-history") and clock > fill_at:
            return [
                {
                    "instId": "BTC-USDT-SWAP",
                    "billId": order_id,
                    "tradeId": order_id,
                    "ordId": order_id,
                    "ts": str(stamp),
                    "fillTime": str(stamp),
                    "side": side,
                    "fillSz": "3",
                    "fillPx": "100",
                    "fee": "0",
                    "feeCcy": "USDT",
                    "fillPnl": "0",
                }
                for order_id, side in orders.values()
            ]
        return []

    def okx_exact(self, path, query, **kwargs):
        if path.endswith("/bills-archive"):
            requests.append((path, query))
            data = (
                [
                    {
                        "billId": "4",
                        "ts": str(stamp),
                        "type": "1",
                        "subType": "11",
                        "ccy": "USDT",
                        "balChg": "-0.25",
                        "fee": "",
                    }
                ]
                if clock > fill_at
                else []
            )
        else:
            data = okx_get(self, path, query, **kwargs)
        return ExactVenueResponse(data, "a" * 64)

    def binance_get(self, path, query):
        requests.append((path, query))
        if path.endswith("/positionSide/dual"):
            return {"dualSidePosition": False}
        if path.endswith("/account"):
            return {
                "positions": [],
                "assets": [
                    {
                        "asset": "USDT",
                        "walletBalance": "100",
                        "marginBalance": "100",
                        "availableBalance": "90",
                    }
                ],
            }
        if path == "/fapi/v1/order":
            order_id, _ = orders[query["origClientOrderId"]]
            return {
                "symbol": query["symbol"],
                "clientOrderId": query["origClientOrderId"],
                "status": "FILLED",
                "orderId": int(order_id),
                "executedQty": "0.03",
                "updateTime": stamp,
            }
        if path.endswith("/userTrades") and clock > fill_at:
            return [
                {
                    "symbol": "BTCUSDT",
                    "id": int(order_id),
                    "orderId": int(order_id),
                    "time": stamp,
                    "side": side.upper(),
                    "qty": "0.03",
                    "price": "100",
                    "commission": "0",
                    "commissionAsset": "USDT",
                }
                for order_id, side in orders.values()
            ]
        if path.endswith("/income") and clock > fill_at:
            return [
                {
                    "incomeType": "TRANSFER",
                    "tranId": 4,
                    "time": stamp,
                    "asset": "USDT",
                    "income": "-0.25",
                }
            ]
        return []

    params = {"connector": connector, "trading_mode": "testnet", "pairs": ["BTC-USDT"]}
    credential = {"api_key": "fixture-key", "api_secret": "fixture-secret"}
    if connector == "okx_perpetual":
        monkeypatch.setattr(OkxVenueLedgerSource, "_get", okx_get)
        monkeypatch.setattr(OkxVenueLedgerSource, "_get_exact", okx_exact)
        source = OkxVenueLedgerSource(
            params, {**credential, "api_passphrase": "fixture-passphrase"}
        )
    else:
        monkeypatch.setattr(BinanceVenueLedgerSource, "_signed_get", binance_get)
        monkeypatch.setattr(
            BinanceVenueLedgerSource, "_server_time_ms", lambda self: int(clock.timestamp() * 1000)
        )
        source = BinanceVenueLedgerSource(spec=params, credential=credential)
    scope = CexRecoveryScope(connector, "testnet", "BTC-USDT", source.recovery_credential)
    run = ExecutionHistoryRun(
        uuid4(), "testnet", "operator_permit", "a" * 64, connector, "b" * 64, "c" * 64
    )
    store = CexRecoveryStore.initialize(
        tmp_path / "cex.sqlite3",
        scope=scope,
        run=run,
        authorization_digest="e" * 64,
        authorization_epoch=1,
        coverage_from=base,
    )
    await reconcile_cex(store, source, now=lambda: clock)
    if connector == "okx_perpetual":
        with pytest.raises(CexRecoveryError, match="client order identity"):
            store.arm_intent("run1/open1", clock)
    for client_id in orders:
        assert store.arm_intent(client_id, clock)
    store = CexRecoveryStore.open(store.path, scope=scope, expected=store.identity())
    clock = base + timedelta(seconds=4)
    result = await reconcile_cex(
        store,
        source,
        now=lambda: clock,
        account_check=source.validate_recovery_account,
        wallet_reader=source.collect_recovery,
    )
    assert result.execution_reconciled and result.pending_orders == 0
    assert not result.venue_reported_cash_flows_complete
    assert result.wallet_movement_count == 1
    assert [event.kind for event in store.history().events].count("execution_fill") == 2
    if connector == "okx_perpetual":
        assert any(
            query.get("ordType") == "twap"
            for path, query in requests
            if path.endswith("/orders-algo-pending")
        )
        assert ("/api/v5/trade/order", {"instId": "BTC-USDT-SWAP", "clOrdId": "open1"}) in requests
    else:
        assert (
            "/fapi/v1/order",
            {"symbol": "BTCUSDT", "origClientOrderId": opening_id},
        ) in requests
