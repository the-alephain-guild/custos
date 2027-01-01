"""Crash the takeover worker on both sides of the signed outbox commit.

Use a signed deployment and policy, a real SQLite file and an in-memory Binance
transport. No engine, real credentials or network services are involved.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import multiprocessing
import os
import sqlite3
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from custos.core.engine_lifecycle import LiveTakeoverRefused
from custos.core.execution_history import read_history
from custos.core.order_reservation_boundary import fill_source_id
from custos.core.runner_fact import (
    RUNNER_FACT_SIGNING_DOMAIN,
    RunnerFactEmitter,
    _canonical_json_bytes,
)
from custos.engines.nautilus.binance_account_reader import BinanceAccountReader
from custos.engines.nautilus.binance_position_takeover import BinancePositionTakeover
from tests.engines.nautilus.test_binance_account_reader import BTC, MADE, Venue, algo, order, trade
from tests.test_binance_position_takeover import ENTRY, STOP, venue_id
from tests.test_live_admission_runtime import live_command
from tests.test_runner_fact_store import INSTANCE_ID, _runner_authority, _runner_fact_store
from tests.test_runner_policy_runtime import _verified_policy


class Exchange(Venue):
    """The entry is filled. Its conditional stop may have triggered while offline."""

    def __init__(self, stopped: bool) -> None:
        super().__init__(
            openOrders=[],
            openAlgoOrders=[] if stopped else [{"clientAlgoId": venue_id(STOP), "symbol": BTC}],
            algoOrder=algo("FINISHED", "78", clientAlgoId=venue_id(STOP))
            if stopped
            else algo("NEW", clientAlgoId=venue_id(STOP)),
            symbolConfig=[{"symbol": BTC, "marginType": "ISOLATED", "leverage": 1}],
        )
        self.answers["/fapi/v3/account"]["positions"] = (
            [] if stopped else [{"symbol": BTC, "positionSide": "BOTH", "positionAmt": "0.010"}]
        )

    def _payload(self, path, parameters):
        if path == "/fapi/v1/order":
            if "orderId" in parameters:
                assert parameters["orderId"] == 78
                return order(
                    orderId=78,
                    clientOrderId="triggered",
                    side="SELL",
                    type="MARKET",
                    reduceOnly=True,
                    avgPrice="89.00",
                )
            assert parameters["origClientOrderId"] == venue_id(ENTRY)
            return order(clientOrderId=venue_id(ENTRY))
        if path == "/fapi/v1/userTrades":
            assert parameters["startTime"] <= MADE + 5 <= parameters["endTime"]
            if parameters["orderId"] == 78:
                return [trade(2, "0.010", orderId=78, side="SELL", price="89.00")]
            assert parameters["orderId"] == 77
            return [trade(1, "0.010")]
        return super()._payload(path, parameters)


async def seed(store, emitter):
    verified = live_command()[2]
    command = verified.command
    assert command.deployment_instance_id == INSTANCE_ID
    await store.record_desired_command(
        command=command,
        command_fingerprint=verified.command_fingerprint,
        verification_receipt=verified.verification_receipt,
    )
    await seed_orders(store, emitter, command)


async def seed_orders(store, emitter, command):
    instance = command.deployment_instance_id
    policy = _verified_policy(
        Ed25519PrivateKey.generate(),
        trading_mode="live",
        tenant_id=command.tenant_id,
        runner_id=command.runner_id,
        expires_at="2030-01-01T00:00:00Z",
    )
    await store.record_verified_runner_safety_policy(policy)
    store.remember_engine_strategy_sync(instance, "SuperTrendStrategy-000")
    store.reserve_order_notional_sync(
        event_id="entry",
        deployment_instance_id=instance,
        client_order_id=ENTRY,
        policy_id=policy.policy.policy_id,
        requested_notional=Decimal("1"),
    )
    for client, direction, role in [(ENTRY, "long", "entry"), (STOP, "sell", "protective_stop")]:
        emitter.remember_order(
            deployment_instance_id=str(instance),
            client_order_id=client,
            direction=direction,
            order_role=role,
        )


async def settle(database: Path, phase: str, *, exchange: Exchange | None = None):
    outbox, store = _runner_fact_store(database)
    emitter = RunnerFactEmitter(outbox, store._identity, lambda: None)
    if phase == "open":
        await seed(store, emitter)
    desired = await store.load_durable_desired_command(INSTANCE_ID)
    authority = replace(_runner_authority(desired), strategy_id=desired.command.strategy_id)
    assert authority.trading_mode == "live"
    await settle_orders(store, emitter, desired, authority, phase, exchange=exchange)


async def settle_orders(store, emitter, desired, authority, phase, *, exchange=None):
    spec = desired.command.to_runtime_spec().model_dump(mode="python")
    venue = exchange or Exchange(stopped=phase != "open")
    if exchange is None:
        venue.answers["/fapi/v1/symbolConfig"][0]["leverage"] = spec["leverage"]
    reader = BinanceAccountReader(venue)
    emit = emitter.emit_sync

    def interrupt(owner, facts):
        closing = facts[0]["venue_trade_id"] == "2"
        if closing and phase == "before":
            os._exit(81)
        result = emit(owner, facts)
        if closing and phase == "after":
            os._exit(82)
        return result

    emitter.emit_sync = interrupt
    takeover = BinancePositionTakeover(
        store=store,
        emitter=emitter,
        authority_for=lambda _: authority,
        reader_for=lambda *_: reader,
        host=None,
        continue_release=None,
        logs=None,
    )
    await takeover.settle(
        verified=desired,
        runtime_spec=spec,
        credential={},
    )


def worker(database: Path, phase: str):
    asyncio.run(settle(database, phase))


def restart(database: Path, phase: str):
    process = multiprocessing.get_context("spawn").Process(target=worker, args=(database, phase))
    process.start()
    process.join(120)
    if process.is_alive():
        process.kill()
        process.join()
        raise TimeoutError(phase)
    assert process.exitcode == {"before": 81, "after": 82}.get(phase, 0), phase


async def inspect_state(database: Path, *, flat: bool, signed: int, released: bool):
    outbox, store = _runner_fact_store(database)
    books = await store.load_takeover_books(INSTANCE_ID)
    assert [lot.quantity for lot in books.lots] == ([] if flat else [Decimal("0.01")])
    assert books.booked == {fill_source_id("venue", str(i)) for i in range(1, 3 if flat else 2)}
    assert {o.client_order_id: o.released for o in books.orders} == {ENTRY: True, STOP: released}
    pending = await outbox.pending()
    assert len(pending) == signed
    public_key = Ed25519PublicKey.from_public_bytes(store._identity.public_key_bytes)
    for i, row in enumerate(pending, 1):
        batch = json.loads(row.payload)
        signature = batch.pop("signature")
        facts = batch.pop("facts")
        assert batch["payload_digest"] == hashlib.sha256(_canonical_json_bytes(facts)).hexdigest()
        public_key.verify(
            base64.urlsafe_b64decode(signature + "=="),
            RUNNER_FACT_SIGNING_DOMAIN + _canonical_json_bytes(batch),
        )
        assert batch["deployment_instance_id"] == str(INSTANCE_ID)
        assert batch["trading_mode"] == "live"
        assert facts[0]["quantity"] == "0.01"
        assert facts[0]["side"] == ("buy" if i == 1 else "sell")
        assert facts[0]["price"] == ("99.5" if i == 1 else "89")
        assert [f["kind"] for f in facts] == ["execution_fill", "fill", "fee"]
        assert [f["seq"] for f in facts] == list(range(i * 3 - 2, i * 3 + 1))
        assert facts[0]["venue_trade_id"] == str(i)
        assert facts[0]["client_order_id"] == (ENTRY if i == 1 else STOP)
    with sqlite3.connect(database) as connection:
        ((run_id,),) = connection.execute("SELECT run_id FROM execution_history_run").fetchall()
        history = read_history(connection, UUID(run_id), after=0, limit=20)
        assert history.run.mode == "live" and history.head == 2 * signed
    return [row.payload for row in pending]


def test_stop_recovers_exactly_once_across_two_process_deaths(tmp_path):
    database = tmp_path / "state.sqlite3"
    restart(database, "open")
    initial = asyncio.run(inspect_state(database, flat=False, signed=1, released=False))
    restart(database, "before")
    assert asyncio.run(inspect_state(database, flat=True, signed=1, released=False)) == initial
    restart(database, "after")
    closed = asyncio.run(inspect_state(database, flat=True, signed=2, released=False))
    assert closed[:1] == initial
    restart(database, "resume")
    assert asyncio.run(inspect_state(database, flat=True, signed=2, released=True)) == closed


@pytest.mark.asyncio
@pytest.mark.parametrize(("field", "value"), [("price", "99.51"), ("commission", "0.0005")])
async def test_changed_signed_entry_blocks_the_stop_before_any_booking(tmp_path, field, value):
    class ChangedReading(Exchange):
        def _payload(self, path, parameters):
            rows = super()._payload(path, parameters)
            if path == "/fapi/v1/userTrades" and parameters["orderId"] == 77:
                rows[0][field] = value
            if field == "price" and path == "/fapi/v1/order" and rows["orderId"] == 77:
                rows["avgPrice"] = value
            return rows

    database = tmp_path / "state.sqlite3"
    await settle(database, "open")
    initial = await inspect_state(database, flat=False, signed=1, released=False)
    with pytest.raises(LiveTakeoverRefused, match="backfill_incomplete"):
        await settle(database, "resume", exchange=ChangedReading(stopped=True))
    assert await inspect_state(database, flat=False, signed=1, released=False) == initial
    await settle(database, "resume")
    closed = await inspect_state(database, flat=True, signed=2, released=True)
    assert closed[:1] == initial


@pytest.mark.asyncio
async def test_one_trade_number_on_both_sides_cannot_be_recovered_as_two_fills(tmp_path):
    class SharedNumber(Exchange):
        def _payload(self, path, parameters):
            rows = super()._payload(path, parameters)
            if path == "/fapi/v1/userTrades" and parameters["orderId"] == 78:
                rows[0]["id"] = 1
            return rows

    database = tmp_path / "state.sqlite3"
    # Both orders filled before the first reading. The two legs net to zero,
    # even when the ledger cannot distinguish their trade identities.
    with pytest.raises(LiveTakeoverRefused, match="backfill_incomplete"):
        await settle(database, "open", exchange=SharedNumber(stopped=True))
    outbox, store = _runner_fact_store(database)
    books = await store.load_takeover_books(INSTANCE_ID)
    assert not books.booked and not books.lots and not await outbox.pending()
    assert len(books.orders) == 2 and not any(o.released for o in books.orders)
    assert store.load_order_reservation_sync(INSTANCE_ID, ENTRY).reserved_notional == 1
