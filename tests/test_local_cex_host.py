from __future__ import annotations

import asyncio
import json
import os
import stat
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest

from custos.core.runner_fact_producer import VenueWalletLedgerWindow
from custos.engines.nautilus import local_cex_host
from tests.test_cex_reconciliation import BASE, Venue


class Source(Venue):
    wallet_records = ()

    async def validate_recovery_account(self):
        if not self.connected:
            raise ConnectionError("fixture disconnected")

    async def collect_recovery(self, start, cutoff):
        return replace(
            await self.collect(start, cutoff),
            wallet_ledger=VenueWalletLedgerWindow(
                "usdm_futures", "fixture-wallet", self.wallet_records
            ),
        )


@pytest.mark.asyncio
async def test_watch_reconciles_after_disconnect_and_never_reuses_cached_success(tmp_path):
    source = Source()
    reports = []
    stop = asyncio.Event()

    def report(state, status):
        reports.append((state, status))
        source.observed += timedelta(seconds=1)
        source.connected = len(reports) != 1
        if len(reports) == 3:
            stop.set()

    await local_cex_host.run_local_cex_observer(
        tmp_path,
        "demo-binance",
        "BTC-USDT",
        source,
        initialize=True,
        interval=0.001,
        stop=stop,
        report=report,
        now=lambda: source.observed,
    )
    assert [state for state, _ in reports] == ["reconciled", "recovery_required", "reconciled"]
    assert reports[1][1] is None
    assert reports[0][1].covered_through == BASE + timedelta(seconds=2)
    assert reports[2][1].covered_through == BASE + timedelta(seconds=4)


@pytest.mark.asyncio
async def test_restart_requires_registered_store_and_reconciles_again(tmp_path):
    source = Source()
    kwargs = dict(now=lambda: source.observed)
    with pytest.raises(local_cex_host.CexRecoveryError, match="not initialized"):
        await local_cex_host.run_local_cex_observer(
            tmp_path, "demo-binance", "BTC-USDT", source, **kwargs
        )
    status = await local_cex_host.run_local_cex_observer(
        tmp_path, "demo-binance", "BTC-USDT", source, initialize=True, **kwargs
    )
    assert status.execution_reconciled
    source.connected = False
    with pytest.raises(ConnectionError):
        await local_cex_host.run_local_cex_observer(
            tmp_path, "demo-binance", "BTC-USDT", source, **kwargs
        )
    source.connected = True
    source.observed += timedelta(seconds=4)
    status = await local_cex_host.run_local_cex_observer(
        tmp_path, "demo-binance", "BTC-USDT", source, **kwargs
    )
    assert status.covered_through == source.observed


@pytest.mark.asyncio
async def test_wallet_income_and_recovery_boundary_commit_together(tmp_path):
    from custos.engines.nautilus.cex_recovery import CexRecoveryScope, CexRecoveryStore

    source = Source()
    row = {
        "venue_id": "TRANSFER:123",
        "venue_kind": "TRANSFER",
        "currency": "USDT",
        "amount_delta": "-0.0123",
        "occurred_at": (BASE + timedelta(seconds=1)).isoformat(),
    }
    source.wallet_records = (row, row)
    status = await local_cex_host.run_local_cex_observer(
        tmp_path, "demo-binance", "BTC-USDT", source, initialize=True, now=lambda: source.observed
    )
    assert status.wallet_movement_count == 1
    assert not status.venue_reported_cash_flows_complete
    root = tmp_path / "cex-observer-binance_perpetual-demo-binance"
    scope = CexRecoveryScope("binance_perpetual", "testnet", "BTC-USDT", source.recovery_credential)
    with local_cex_host._exclusive_observer(root, initialize=False) as lock:
        store = CexRecoveryStore.open(
            root / "history.sqlite3",
            scope=scope,
            expected=local_cex_host._read_pin(root / "minimum-version.json", lock),
            observer=True,
        )
    events = store.history().events
    assert [event.kind for event in events] == ["cex_wallet_movement", "cex_recovery_boundary"]
    assert json.loads(events[0].payload_json)["amount_delta"] == "-0.0123"


@pytest.mark.asyncio
async def test_conflicting_cash_movement_preserves_prior_covered_through(tmp_path):
    source = Source()
    kwargs = dict(now=lambda: source.observed)
    first = await local_cex_host.run_local_cex_observer(
        tmp_path, "demo-binance", "BTC-USDT", source, initialize=True, **kwargs
    )
    source.observed += timedelta(seconds=2)
    row = {
        "venue_id": "TRANSFER:12",
        "venue_kind": "TRANSFER",
        "currency": "USDT",
        "amount_delta": "2",
        "occurred_at": (first.covered_through + timedelta(seconds=1)).isoformat(),
    }
    source.wallet_records = (row, {**row, "amount_delta": "-2"})
    with pytest.raises(local_cex_host.CexRecoveryError, match="conflicting facts"):
        await local_cex_host.run_local_cex_observer(
            tmp_path, "demo-binance", "BTC-USDT", source, **kwargs
        )
    source.wallet_records = (row,)
    status = await local_cex_host.run_local_cex_observer(
        tmp_path, "demo-binance", "BTC-USDT", source, **kwargs
    )
    assert status.covered_through == source.observed and status.wallet_movement_count == 1


@pytest.mark.asyncio
async def test_lock_replacement_does_not_allow_second_observer_or_update_pin(tmp_path):
    source = Source()
    options = dict(now=lambda: source.observed)
    await local_cex_host.run_local_cex_observer(
        tmp_path, "demo-binance", "BTC-USDT", source, initialize=True, **options
    )
    directory = tmp_path / "cex-observer-binance_perpetual-demo-binance"
    pin = directory / "minimum-version.json"
    lock = directory / "observer.lock"
    anchor = pin.read_bytes()
    collect = source.collect_recovery
    source.observed += timedelta(seconds=2)

    async def replace_lock(start, cutoff):
        lock.rename(directory / "old.lock")
        with pytest.raises(local_cex_host.CexRecoveryError, match="lock is missing"):
            await local_cex_host.run_local_cex_observer(
                tmp_path, "demo-binance", "BTC-USDT", source, **options
            )
        lock.touch(mode=0o600)
        with pytest.raises(local_cex_host.CexRecoveryError, match="another lock"):
            await local_cex_host.run_local_cex_observer(
                tmp_path, "demo-binance", "BTC-USDT", source, **options
            )
        return await collect(start, cutoff)

    source.collect_recovery = replace_lock
    with pytest.raises(local_cex_host.CexRecoveryError, match="lock is missing or replaced"):
        await local_cex_host.run_local_cex_observer(
            tmp_path, "demo-binance", "BTC-USDT", source, **options
        )
    assert pin.read_bytes() == anchor


def test_cli_seals_credentials_and_rejects_wrong_venue_scope(tmp_path, monkeypatch, capsys):
    from custos.cli.subcommands import main
    from custos.local import cex_vault

    recipient = "age1public"
    fake_key = "fixture-api-key"
    fake_secret = "fixture-api-secret"
    output = tmp_path / "binance.enc"
    values = iter([fake_key, fake_secret])
    captured = {}
    monkeypatch.setattr(cex_vault.getpass, "getpass", lambda _: next(values))
    monkeypatch.setattr(cex_vault, "system_path", lambda path: path)

    def seal(argv, **kwargs):
        assert fake_key not in repr(argv) and fake_secret not in repr(argv)
        assert fake_key not in repr(kwargs["env"]) and fake_secret not in repr(kwargs["env"])
        captured.update(json.loads(kwargs["input"]))
        return SimpleNamespace(
            stdout=json.dumps({"sops": {"age": [{"recipient": recipient}]}}).encode()
        )

    monkeypatch.setattr(cex_vault.subprocess, "run", seal)
    assert (
        main(
            [
                "local",
                "cex-seal",
                "--connector",
                "binance_perpetual",
                "--pair",
                "BTC-USDT",
                "--credential-id",
                "binance",
                "--age-recipient",
                recipient,
                "--sops",
                "/opt/custos/tools/sops",
                "--output",
                str(output),
            ]
        )
        == 0
    )
    assert stat.S_IMODE(os.stat(output).st_mode) == 0o600
    assert fake_secret not in output.read_text()
    result = capsys.readouterr()
    assert fake_key not in result.out and fake_secret not in result.err
    monkeypatch.setattr(cex_vault, "_read_vault_entry", lambda *_: captured)
    assert cex_vault.read_demo_cex_credential(
        None, "binance", "binance_perpetual", "BTC-USDT", "global"
    ) == {
        "api_key": fake_key,
        "api_secret": fake_secret,
    }
    with pytest.raises(ValueError, match="scope differs"):
        cex_vault.read_demo_cex_credential(None, "binance", "okx_perpetual", "BTC-USDT", "global")


def test_preflight_cli_uses_protected_profile_and_emits_no_trading_authority(
    tmp_path, monkeypatch, capsys
):
    from custos.cli.subcommands import main
    from custos.engines.nautilus import okx_ledger
    from custos.local import cex_vault, production_identity

    source = Source()
    source.recovery_connector = "okx_perpetual"
    spec_received = []

    def reader(spec, credential, *, direct):
        spec_received.append(spec)
        assert direct and credential == {"api_secret": "fixture-secret"}
        return source

    async def observer(root, alias, pair, reader_, *, initialize, stop, report):
        assert root == tmp_path and alias == "okx-demo" and pair == "BTC-USDT"
        assert reader_ is source and initialize and stop is None
        return local_cex_host.CexRecoveryStatus(BASE, True, False, 0, 1, BASE, 2)

    profile = object()
    monkeypatch.setattr(production_identity, "PRODUCTION_STATE_ROOT", tmp_path)
    monkeypatch.setattr(production_identity, "load_production_identity", lambda: profile)
    monkeypatch.setattr(
        cex_vault,
        "read_demo_cex_credential",
        lambda profile_, *args: {"api_secret": "fixture-secret"},
    )
    monkeypatch.setattr(okx_ledger, "OkxVenueLedgerSource", reader)
    monkeypatch.setattr(local_cex_host, "run_local_cex_observer", observer)
    assert (
        main(
            [
                "local",
                "cex-preflight",
                "--connector",
                "okx_perpetual",
                "--region",
                "eea",
                "--pair",
                "BTC-USDT",
                "--credential-id",
                "okx-demo",
                "--initialize",
            ]
        )
        == 0
    )
    assert spec_received[0]["nautilus_config"]["venue"] == {"region": "eea"}
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "reconciled" and result["execution_enabled"] is False
    assert result["wallet_movement_count"] == 1
    assert result["funding_wallet_covered_through"] == BASE.isoformat()
    assert result["funding_wallet_movement_count"] == 2
