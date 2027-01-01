"""A recovered Binance ledger must split on, and sort across, the exact UTC boundary."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

from tests.test_ledger_periods import COMPLETE, Runner, at_ms, day, named


def test_first_midnight_splits_venue_windows_at_the_exact_millisecond(tmp_path, monkeypatch):
    from tests.engines.nautilus.test_binance_cash_ledger import FIRST, LAST, Venue

    class Market(Venue):
        def at_userTrades(self, query):  # noqa: N802 - venue endpoint
            return [
                {
                    "symbol": "BTCUSDT",
                    "id": index,
                    "orderId": 500 + index,
                    "side": "BUY" if index % 2 else "SELL",
                    "price": "60132",
                    "qty": "0.001",
                    "commissionAsset": "USDT",
                    "commission": "0.0240528",
                    "time": at,
                }
                for index, at in enumerate(range(LAST - 2, LAST + 2), 1)
                if int(query["startTime"]) <= at <= int(query["endTime"])
            ]

    runner = Runner(tmp_path / "state.sqlite3", monkeypatch)
    market = Market(monkeypatch)
    assert market.source.follow_wallet(runner.kept)
    runner.deployment = replace(
        runner.deployment, authority=replace(runner.deployment.authority, trading_mode="live")
    )

    async def ledger(_instance, start, end):
        market.now = at_ms(end) + 1000
        return await market.source.collect(start, end)

    async def wallet(_instance):
        return await market.source.observe_wallet()

    monkeypatch.setattr(runner, "runner_fact_venue_ledger", ledger)
    monkeypatch.setattr(runner, "runner_fact_wallet", wallet)
    runner.run(day(0) - timedelta(seconds=1), watch=True)
    assert runner.kept(market.source.wallet_account).trail.since_ms <= FIRST
    runner.run(day(0, 23, 59, 59))
    for index, at in enumerate(range(LAST - 2, LAST + 2), 1):
        market.move("COMMISSION", index, "-0.0240528", at)
    runner.run(day(1, 0, 0, 1))
    runner.run(day(2, 0, 0, 1))
    assert runner.periods() == named(day(0), day(1), day(2))
    facts = runner.facts()
    manifests = [f for f in facts if f["kind"] == "venue_ledger_snapshot_manifest"]
    assert len(manifests) == 2
    for manifest, ids in zip(manifests, [["1", "2"], ["3", "4"]], strict=True):
        assert manifest["completeness"] == COMPLETE
        chunks = [
            f
            for f in facts
            if f["kind"] == "venue_ledger_snapshot_chunk"
            and f["snapshot_id"] == manifest["snapshot_id"]
        ]
        assert [fill["venue_trade_id"] for chunk in chunks for fill in chunk["fills"]] == ids
        assert [fee["fee_id"] for chunk in chunks for fee in chunk["fees"]] == [
            f"trade:BTCUSDT:{trade_id}:commission" for trade_id in ids
        ]
    reading = runner.kept(market.source.wallet_account).trail.readings["USDT"]
    assert reading.balance == Decimal("999.9037888")
