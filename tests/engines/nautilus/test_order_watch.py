"""What a running deployment does about an order whose state it cannot account for.

The strategy's own cancel can be refused, an order can go unanswered, and the engine can
write down an answer the venue never gave. Each used to leave an order that can still fill
with nobody asking about it, while the next entry went out beside it.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace as NS
from urllib.error import HTTPError
from uuid import uuid4

import pytest
from structlog.testing import capture_logs

pytest.importorskip("nautilus_trader")

from custos_toolkit_nautilus.adapter.entry_order_ids import new_entry_order_id  # noqa: E402
from nautilus_trader.adapters.binance import (  # noqa: E402
    decode_binance_futures_client_order_id,
    decode_binance_spot_client_order_id,
)

from custos.engines.nautilus import host as nautilus_host  # noqa: E402
from custos.engines.nautilus.binance_ledger import (  # noqa: E402
    BinanceVenueLedgerError,
    BinanceVenueLedgerSource,
    venue_client_order_id,
)
from custos.engines.nautilus.cancel_discipline import CancelDiscipline, PartitionGate  # noqa: E402
from custos.engines.nautilus.order_watch import (  # noqa: E402
    OrderIssue,
    OrderWatch,
    VenueOrderStanding,
)
from tests.engines.nautilus.test_cancel_discipline import (  # noqa: E402,F401
    CANCELED,
    UNCLASSIFIED,
    OrderAccepted,
    OrderCancelRejected,
    OrderPendingCancel,
    _Clock,
    _deployed,
    _events,
    _Order,
    clock,
    host,
)

PERP = "BTCUSDT-PERP.BINANCE"
UUID_HEX = "550e8400e29b41d4a716446655440000"


# Named as nautilus names them: the watch dispatches on the event's type name.
class OrderRejected:
    def __init__(self, order_id: str, reason: str) -> None:
        self.client_order_id, self.reason, self.instrument_id = order_id, reason, PERP


class OrderCanceled:
    def __init__(self, order_id: str, *, reconciliation: bool) -> None:
        self.client_order_id, self.instrument_id = order_id, PERP
        self.reconciliation = reconciliation


class _Rig:
    """An OrderWatch over a real discipline, a scripted venue and a clock the test moves."""

    def __init__(self, *, cancel_answer=UNCLASSIFIED, standing=None, lookup=None) -> None:
        self.clock = _Clock()
        self.orders: dict[str, NS] = {}
        self.cancel_answer = cancel_answer
        self.standing = standing
        self.cancels: list[tuple[str, float]] = []
        self.lookups: list[str] = []
        self.holds: list[bool] = []
        self.reported: list[tuple[str, str]] = []
        self.discipline = CancelDiscipline(
            deployment_instance_id="d",
            classify=lambda _reason: None,
            partition=PartitionGate(None, self.clock),
            clock=self.clock,
        )
        self.watch = OrderWatch(
            deployment_instance_id="d",
            discipline=self.discipline,
            clock=self.clock,
            cached_order=self.orders.get,
            adds_exposure=lambda order: not order.is_reduce_only,
            hold=self.holds.append,
            report=lambda issue: self.reported.append((issue.client_order_id, issue.reason)),
            lookup=lookup if standing is None else self._look_up,
        )

    def order(self, order_id: str, *, reduce_only: bool = False, filled: str = "0") -> NS:
        order = self.orders[order_id] = NS(
            client_order_id=order_id,
            instrument_id=PERP,
            is_reduce_only=reduce_only,
            is_closed=False,
            is_pending_cancel=False,
            filled_qty=Decimal(filled),
        )
        return order

    async def _look_up(self, instrument_id: str, order_id: str) -> VenueOrderStanding:
        assert instrument_id == PERP
        self.lookups.append(order_id)
        answer = self.standing
        if isinstance(answer, Exception):
            raise answer
        return answer

    def event(self, event: object) -> None:
        self.discipline.on_order_event(event)
        self.watch.on_order_event(event)

    def refuse(self, order_id: str) -> None:
        self.event(OrderPendingCancel(order_id))
        self.event(OrderCancelRejected(order_id, UNCLASSIFIED))

    def cancel_order(self, order_id: str) -> None:
        self.cancels.append((order_id, self.clock.now - 1_000.0))
        self.event(OrderPendingCancel(order_id))
        if self.cancel_answer is CANCELED:
            self.orders[order_id].is_closed = True
            self.event(OrderCanceled(order_id, reconciliation=False))
        else:
            self.event(OrderCancelRejected(order_id, self.cancel_answer))

    def run(self, seconds: int, inflight=()) -> None:
        async def go() -> None:
            for _ in range(seconds):
                await self.watch.tick(self, inflight)
                self.clock.advance(1)

        asyncio.run(go())


def test_a_refused_cancel_of_the_strategy_is_sent_again_until_the_venue_takes_it() -> None:
    rig = _Rig()
    rig.order("entry-1")
    rig.refuse("entry-1")

    rig.run(5)
    assert [at for _id, at in rig.cancels] == [2.0]
    assert rig.holds == [], "while it is being asked for, nothing is held"

    rig.cancel_answer = CANCELED
    rig.run(30)
    assert [at for _id, at in rig.cancels] == [2.0, 6.0]
    assert (rig.holds, rig.watch.issues) == ([], ())


def test_a_cancel_refused_every_time_holds_new_exposure_and_is_reported_once() -> None:
    rig = _Rig()
    entry = rig.order("entry-1")
    rig.refuse("entry-1")

    with capture_logs() as logs:
        rig.run(200)

    # The first one was the strategy's; the five that follow are the discipline's.
    assert [at for _id, at in rig.cancels] == [2.0, 6.0, 14.0, 30.0, 62.0]
    assert rig.reported == [("entry-1", "cancel_refused")]
    assert rig.holds == [True]
    (alert,) = _events(logs, "nt_order_needs_attention")
    assert (alert["log_level"], alert["reason"]) == ("error", "cancel_refused")

    # It leaves the venue some other way: whoever cancelled it by hand need do nothing here.
    entry.is_closed = True
    rig.run(1)
    assert rig.holds == [True, False]
    assert rig.watch.issues == ()


def test_a_cancel_that_overtakes_its_order_is_sent_again_once_the_order_is_there() -> None:
    """Order and cancel are separate requests to Binance, so the cancel can get there first
    and be told there is no such order -- which then arrives and rests."""
    rig = _Rig()
    entry = rig.order("entry-1")
    rig.cancel_answer = "Unknown order sent."
    rig.cancel_order("entry-1")
    rig.run(1, [entry])
    rig.event(OrderAccepted("entry-1"))
    rig.cancel_answer = CANCELED
    rig.run(10)
    assert [at for _id, at in rig.cancels] == [0.0, 2.0]
    assert entry.is_closed
    assert rig.holds == []


def test_a_refused_cancel_of_an_order_that_only_reduces_is_left_alone() -> None:
    rig = _Rig()
    rig.order("stop-1", reduce_only=True)
    rig.refuse("stop-1")
    rig.run(120)
    assert (rig.cancels, rig.holds) == ([], [])


def test_a_cancel_refused_without_a_reason_to_keep_it_is_dropped_once_the_order_fills() -> None:
    rig = _Rig()
    rig.order("entry-1").is_closed = True
    rig.refuse("entry-1")
    rig.run(120)
    assert (rig.cancels, rig.holds) == ([], [])


def test_an_order_nobody_answers_holds_new_exposure_until_it_is_answered() -> None:
    rig = _Rig()
    entry, stop = rig.order("entry-1"), rig.order("stop-1", reduce_only=True)
    rig.run(30, [entry, stop])
    assert rig.holds == []
    rig.run(1, [entry, stop])
    assert rig.reported == [("entry-1", "unanswered")]
    assert rig.holds == [True]
    rig.run(1, [])
    assert rig.holds == [True, False]


def test_the_engines_own_rejection_holds_new_exposure_before_the_next_order_can_leave() -> None:
    rig = _Rig()
    rig.order("entry-1").is_closed = True
    rig.event(OrderRejected("entry-1", "INFLIGHT_TIMEOUT"))
    assert rig.holds == [True], "not a tick later: the strategy may enter in this very event"
    assert rig.reported == [("entry-1", "unconfirmed")]
    rig.run(600)
    assert rig.holds == [True], "with nobody to ask, only a restart can tell"


def test_a_rejection_from_the_venue_is_an_answer() -> None:
    rig = _Rig(standing=VenueOrderStanding("absent"))
    rig.order("entry-1").is_closed = True
    rig.event(OrderRejected("entry-1", "Margin is insufficient."))
    rig.run(60)
    assert (rig.holds, rig.lookups) == ([], [])


def test_an_order_the_venue_never_had_releases_the_hold_without_an_alert() -> None:
    rig = _Rig(standing=VenueOrderStanding("absent"))
    rig.order("entry-1").is_closed = True
    rig.event(OrderRejected("entry-1", "INFLIGHT_TIMEOUT"))
    rig.run(10)
    assert (rig.lookups, rig.holds) == (["entry-1"], [True])
    rig.run(1)
    assert (rig.lookups, rig.holds) == (["entry-1"] * 2, [True, False])
    assert rig.reported == []


def test_an_order_the_engine_gave_up_but_the_venue_has_is_held_until_it_is_gone() -> None:
    rig = _Rig(standing=VenueOrderStanding("resting"))
    rig.order("entry-1").is_closed = True
    rig.event(OrderRejected("entry-1", "INFLIGHT_TIMEOUT"))
    rig.run(100)
    assert rig.reported == [("entry-1", "still_at_venue")]
    assert rig.holds == [True]
    rig.standing = VenueOrderStanding("over")
    rig.run(31)
    assert rig.holds == [True, False]


def test_a_fill_the_engine_never_booked_is_held_and_named() -> None:
    rig = _Rig(standing=VenueOrderStanding("over", Decimal("0.4")))
    rig.order("entry-1", filled="0.1").is_closed = True
    rig.event(OrderRejected("entry-1", "INFLIGHT_TIMEOUT"))
    rig.run(300)
    assert rig.reported == [("entry-1", "fill_not_booked")]
    assert rig.holds == [True]


def test_a_venue_that_cannot_be_asked_is_reported_after_a_while_and_asked_on() -> None:
    rig = _Rig(standing=RuntimeError("unreachable"))
    rig.order("entry-1").is_closed = True
    rig.event(OrderRejected("entry-1", "INFLIGHT_TIMEOUT"))
    rig.run(29)
    assert (rig.holds, rig.reported) == ([True], [])
    rig.run(5)
    assert rig.reported == [("entry-1", "unconfirmed")]
    rig.standing = VenueOrderStanding("absent")
    rig.run(25)
    assert rig.holds == [True, False]


@pytest.mark.parametrize(
    ("standing", "holds"),
    [
        (VenueOrderStanding("over"), [True, False]),
        (VenueOrderStanding("resting"), [True]),
        (None, []),
    ],
)
def test_a_cancel_only_reconciliation_calls_done_is_checked_where_it_can_be(
    standing, holds
) -> None:
    rig = _Rig(standing=standing)
    rig.order("entry-1")
    rig.event(OrderPendingCancel("entry-1"))
    rig.orders["entry-1"].is_closed = True
    rig.event(OrderCanceled("entry-1", reconciliation=True))
    rig.run(3)
    assert rig.holds == holds


def test_an_order_reconciliation_found_cancelled_raises_no_question() -> None:
    """At a start the account's old orders are replayed; nobody here asked to cancel them."""
    rig = _Rig(standing=VenueOrderStanding("resting"))
    rig.event(OrderCanceled("old-1", reconciliation=True))
    rig.run(3)
    assert (rig.holds, rig.lookups) == ([], [])


def _unowned(rig: _Rig, order_id: str = UUID_HEX) -> NS:
    order = rig.order(order_id)
    rig.watch.unowned_at_start([order])
    return order


def test_an_order_not_followed_at_the_start_holds_its_own_instrument_only() -> None:
    """The strategy keeps its entries on that instrument back. Its other ones go on."""
    rig = _Rig(standing=VenueOrderStanding("resting"))
    with capture_logs() as logs:
        _unowned(rig)
        rig.run(3)
    assert (rig.holds, rig.lookups) == ([], [])
    assert rig.reported == [(UUID_HEX, "unowned_at_start")]
    (alert,) = _events(logs, "nt_order_needs_attention")
    assert (alert["client_order_id"], alert["new_exposure"]) == (UUID_HEX, "held_on_instrument")
    assert alert["action"].startswith("cancel the order at the venue")


@pytest.mark.parametrize(
    ("booked", "standing", "left"),
    [
        ("0", VenueOrderStanding("over"), []),
        ("2", VenueOrderStanding("over", Decimal("2")), []),
        ("0", VenueOrderStanding("over", Decimal("2")), ["fill_not_booked"]),
        ("0", VenueOrderStanding("resting"), ["still_at_venue"]),
    ],
)
def test_the_end_of_an_order_not_followed_is_checked_with_the_venue_first(
    booked, standing, left
) -> None:
    rig = _Rig(standing=standing)
    order = _unowned(rig)
    order.is_closed, order.filled_qty = True, Decimal(booked)
    rig.event(OrderCanceled(UUID_HEX, reconciliation=False))
    assert rig.holds == [True], "before the strategy's next bar, not at the next round"
    rig.run(3)
    assert [issue.reason for issue in rig.watch.issues] == left
    assert rig.holds == ([True] if left else [True, False])


def test_the_end_of_an_order_the_venue_cannot_be_asked_about_is_taken_as_it_is() -> None:
    old_form = "O-20261224-060000-abc-000-1"
    for rig, order_id in ((_Rig(), UUID_HEX), (_Rig(standing=RuntimeError()), old_form)):
        _unowned(rig, order_id).is_closed = True
        rig.run(2)
        assert (rig.watch.issues, rig.holds, rig.lookups) == ((), [], [])


def test_a_fill_the_strategy_did_not_send_is_said_and_holds_nothing() -> None:
    rig = _Rig()
    with capture_logs() as logs:
        rig.watch.unfollowed_fill("web-1", PERP)
        rig.run(2)
    assert rig.reported == [("web-1", "unfollowed_fill")]
    assert (rig.watch.issues, rig.holds) == ((), [])
    assert _events(logs, "nt_order_needs_attention")[0]["new_exposure"] == "open"


# Through the host


@pytest.mark.asyncio
async def test_the_host_takes_over_a_refused_cancel_and_says_when_it_cannot(
    host,  # noqa: F811
    clock,  # noqa: F811
    monkeypatch,
) -> None:
    monkeypatch.setattr(nautilus_host, "_ORDER_WATCH_INTERVAL_SECS", 0.001)
    strategy, instance = await _deployed(
        host, "watch-refused", lambda _id: UNCLASSIFIED, orders=[_Order("entry-1")]
    )
    try:
        strategy.cancel_order("entry-1")
        assert host.orders_needing_attention(instance) == ()
        with capture_logs() as logs:
            for _ in range(8):
                clock.advance(60)
                await asyncio.sleep(0.01)
        assert strategy.cancels == ["entry-1"] * 6
        (issue,) = host.orders_needing_attention(instance)
        assert (issue.client_order_id, issue.reason) == ("entry-1", "cancel_refused")
        assert len(_events(logs, "nt_order_needs_attention")) == 1

        strategy.node.cache.orders.clear()
        await asyncio.sleep(0.01)
        assert host.orders_needing_attention(instance) == ()
    finally:
        await host.stop(instance)
    await asyncio.sleep(0)
    assert instance not in host._order_watches  # noqa: SLF001 - ends with the run


@pytest.mark.asyncio
async def test_the_hosts_hold_reaches_the_order_gate_and_the_strategy(host) -> None:  # noqa: F811
    held: list[bool] = []
    told: list[bool] = []
    # A strategy on a toolkit from before this cannot be told; the gate refuses all the same.
    for strategy in (NS(hold_new_exposure=told.append), NS()):
        watch = host._new_order_watch(  # noqa: SLF001 - the wiring under test
            "instance",
            cache=NS(order=lambda _id: None),
            discipline=NS(),
            boundary=NS(hold_new_exposure=held.append),
            ledger=None,
            strategy=strategy,
        )
        watch.on_order_event(OrderRejected("entry-1", "INFLIGHT_TIMEOUT"))
    assert (held, told) == ([True, True], [True])


@pytest.mark.asyncio
async def test_entries_the_strategy_found_and_cannot_follow_reach_the_alert(
    host,  # noqa: F811
    clock,  # noqa: F811
    monkeypatch,
) -> None:
    monkeypatch.setattr(nautilus_host, "_ORDER_WATCH_INTERVAL_SECS", 0.001)
    found = _Order("old-1")
    strategy, instance = await _deployed(
        host, "watch-unowned", lambda _id: CANCELED, orders=[found]
    )
    strategy.unowned_entry_orders = lambda: [found] if found in strategy.node.cache.orders else []
    try:
        await asyncio.sleep(0.02)
        (issue,) = host.orders_needing_attention(instance)
        assert (issue.client_order_id, issue.reason) == ("old-1", "unowned_at_start")
        assert strategy.cancels == [], "it may be another deployment's"
        strategy.node.cache.orders.clear()
        await asyncio.sleep(0.02)
        assert host.orders_needing_attention(instance) == ()
    finally:
        await host.stop(instance)


@pytest.mark.asyncio
async def test_a_position_without_a_stop_is_said_while_the_run_trades(
    host,  # noqa: F811
    monkeypatch,
) -> None:
    monkeypatch.setattr(nautilus_host, "_STANDING_REPORT_INTERVAL_SECS", 0.001)
    strategy, instance = await _deployed(host, "standing", lambda _id: CANCELED)
    runtime = host._active_nodes[instance]  # noqa: SLF001 - the wiring under test
    bare = [
        NS(
            instrument_id=PERP,
            side="long",
            quantity=Decimal("0.03"),
            since_ns=0,
            attempts=1,
            reason="unanswered",
            code=None,
        )
    ]
    answers = [lambda: tuple(bare)]
    strategy.unprotected_positions = lambda: answers[-1]()

    async def said(name: str) -> int:
        with capture_logs() as logs:
            await asyncio.sleep(0.02)
        return len(_events(logs, name))

    try:
        assert await said("runner_position_unprotected") == 0, "it has yet to start trading"
        runtime.seen.ready = True
        for held_back in (host._stopping, host._takeovers):  # noqa: SLF001
            held_back.add(instance)
            assert await said("runner_position_unprotected") == 0
            held_back.discard(instance)
        assert await said("runner_position_unprotected") == 1

        answers.append(lambda: 1 / 0)
        with capture_logs() as logs:
            await asyncio.sleep(0.02)
        assert len(_events(logs, "nt_standing_report_failed")) > 1
        assert _events(logs, "runner_position_protected") == [], "no answer is not protection"
        answers.append(tuple)
        assert await said("runner_position_protected") == 1
    finally:
        await host.stop(instance)


@pytest.mark.asyncio
async def test_a_fill_the_strategy_reports_reaches_the_alert(
    host,  # noqa: F811
    clock,  # noqa: F811
    monkeypatch,
) -> None:
    monkeypatch.setattr(nautilus_host, "_ORDER_WATCH_INTERVAL_SECS", 0.001)
    strategy, instance = await _deployed(host, "watch-fill", lambda _id: CANCELED)
    fills = [("web-1", PERP)]
    strategy.take_unfollowed_fills = lambda: [fills.pop()] if fills else []
    try:
        with capture_logs() as logs:
            await asyncio.sleep(0.02)
        (alert,) = _events(logs, "nt_order_needs_attention")
        assert (alert["client_order_id"], alert["reason"]) == ("web-1", "unfollowed_fill")
        assert host.orders_needing_attention(instance) == ()
    finally:
        await host.stop(instance)


@pytest.mark.asyncio
async def test_nothing_is_asked_while_the_deployment_is_being_stopped(
    host,  # noqa: F811
    clock,  # noqa: F811
    monkeypatch,
) -> None:
    monkeypatch.setattr(nautilus_host, "_ORDER_WATCH_INTERVAL_SECS", 0.001)
    strategy, instance = await _deployed(
        host, "watch-stopping", lambda _id: UNCLASSIFIED, orders=[_Order("entry-1")]
    )
    try:
        strategy.cancel_order("entry-1")
        host._stopping.add(instance)  # noqa: SLF001 - as the stop itself does
        for _ in range(3):
            clock.advance(60)
            await asyncio.sleep(0.01)
        assert strategy.cancels == ["entry-1"], "the stop sends its own"
        host._stopping.discard(instance)  # noqa: SLF001
        await asyncio.sleep(0.01)
        assert strategy.cancels == ["entry-1"] * 2
    finally:
        host._stopping.discard(instance)  # noqa: SLF001
        strategy.node.cache.orders.clear()  # or the stop waits for it
        await host.stop(instance)


@pytest.mark.parametrize(
    ("holds", "exposure"), [("all", "held"), ("instrument", "held_on_instrument"), ("none", "open")]
)
def test_the_signed_log_names_the_order_the_reason_and_what_to_do(
    host,  # noqa: F811
    monkeypatch,
    holds,
    exposure,
) -> None:
    signed: list[tuple] = []
    authority = NS(stream_key="stream")
    log = NS(emit_sync=lambda who, **fact: signed.append((who, fact)))
    monkeypatch.setattr(host, "_runtime_log", lambda: log)
    monkeypatch.setitem(host._runner_fact_contexts, "instance", (NS(authority=authority),))  # noqa: SLF001
    monkeypatch.setattr(
        nautilus_host, "runner_fact_event_id", lambda *parts: "|".join(map(str, parts))
    )
    issue = OrderIssue("entry-1", PERP, "cancel_refused", holds)
    host._sign_order_issue("instance", issue)  # noqa: SLF001
    assert signed == [
        (
            authority,
            {
                "level": "ERROR",
                "component": "custos.orders",
                "message": "order_needs_attention",
                "structured_fields": {
                    "client_order_id": "entry-1",
                    "instrument_id": PERP,
                    "reason": "cancel_refused",
                    "new_exposure": exposure,
                    "action": "cancel the order at the venue; the hold ends by itself",
                },
                "correlation_id": "stream|order_needs_attention|entry-1|cancel_refused",
            },
        )
    ]


# What Binance says of one order


MARKED = str(
    new_entry_order_id(
        NS(trader_id="CUSTOS-0123456789abcdef0123", generate_client_order_id=lambda: uuid4().hex)
    )
)


@pytest.mark.parametrize(
    "client_order_id", [UUID_HEX, "550e8400-e29b-41d4-a716-446655440000", MARKED]
)
def test_the_id_looked_up_is_the_one_the_engines_adapter_sent(client_order_id) -> None:
    futures = venue_client_order_id(client_order_id, futures=True)
    spot = venue_client_order_id(client_order_id, futures=False)
    assert futures.startswith("x-") and spot.startswith("x-") and futures != spot
    assert decode_binance_futures_client_order_id(futures) == client_order_id
    assert decode_binance_spot_client_order_id(spot) == client_order_id


@pytest.mark.parametrize("client_order_id", ["O-20260305-120000-001-001-1", UUID_HEX.upper()])
def test_an_id_of_another_form_is_refused_not_looked_up(client_order_id) -> None:
    with pytest.raises(BinanceVenueLedgerError):
        venue_client_order_id(client_order_id, futures=True)


def _ledger(connector: str) -> BinanceVenueLedgerSource:
    return BinanceVenueLedgerSource(
        spec={"trading_mode": "testnet", "connector": connector, "pairs": ["BTC-USDT"]},
        credential={"api_key": "k", "api_secret": "s"},
    )


@pytest.mark.parametrize(
    ("connector", "instrument_id", "path"),
    [
        ("binance_perpetual", PERP, "/fapi/v1/order"),
        ("binance", "BTCUSDT.BINANCE", "/api/v3/order"),
    ],
)
@pytest.mark.parametrize(
    ("status", "filled", "expected"),
    [
        ("NEW", "0", VenueOrderStanding("resting")),
        ("PARTIALLY_FILLED", "0.4", VenueOrderStanding("resting", Decimal("0.4"))),
        ("FILLED", "1", VenueOrderStanding("over", Decimal("1"))),
        ("CANCELED", "0", VenueOrderStanding("over")),
    ],
)
def test_one_orders_standing_is_read_from_its_own_endpoint(
    monkeypatch, connector, instrument_id, path, status, filled, expected
) -> None:
    asked: list[tuple[str, dict]] = []

    def answer(_self, asked_path, parameters):
        asked.append((asked_path, parameters))
        return {
            "symbol": "BTCUSDT",
            "clientOrderId": parameters["origClientOrderId"],
            "status": status,
            "executedQty": filled,
        }

    monkeypatch.setattr(BinanceVenueLedgerSource, "_signed_get", answer)
    standing = asyncio.run(_ledger(connector).order_standing(instrument_id, UUID_HEX))
    assert standing == expected
    assert asked[0][0] == path and asked[0][1]["symbol"] == "BTCUSDT"


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ('{"code":-2013,"msg":"Order does not exist."}', VenueOrderStanding("absent")),
        ('{"code":-1021,"msg":"Timestamp for this request is outside"}', None),
        ("<html>bad gateway</html>", None),
    ],
)
def test_only_binances_own_no_such_order_means_absent(body, expected) -> None:
    ledger = _ledger("binance_perpetual")
    ledger._opener = _http_failure(400, body.encode())
    reading = ledger.order_standing(PERP, UUID_HEX)
    if expected is None:
        with pytest.raises(BinanceVenueLedgerError):
            asyncio.run(reading)
    else:
        assert asyncio.run(reading) == expected


def _http_failure(status: int, body: bytes):
    def refuse(request, **_kwargs):
        raise HTTPError(request.full_url, status, "refused", {}, BytesIO(body))

    return NS(open=refuse)


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (400, b'{"code":-2013,"status":"NEW"}'),
        (429, b'{"code":-2013}'),
        (503, b'{"code":-2013}'),
        (401, b'{"code":-2013}'),
        (400, b'{"code":-1021,"code":-2013}'),
        (400, b'{"code":-2013,"extra":NaN}'),
        (400, b'{"code":-2013}' + b" " * 512 + b"invalid"),
    ],
)
def test_unreliable_order_answers_cannot_release_new_exposure(status, body) -> None:
    ledger = _ledger("binance_perpetual")
    ledger._opener = _http_failure(status, body)
    rig = _Rig(lookup=ledger.order_standing)
    rig.order(UUID_HEX).is_closed = True
    rig.event(OrderRejected(UUID_HEX, "INFLIGHT_TIMEOUT"))
    rig.run(31)
    assert rig.holds == [True]
    assert rig.reported == [(UUID_HEX, "unconfirmed")]

    ledger._opener = _http_failure(400, b'{"code":-2013}')
    rig.run(10)
    assert rig.holds == [True]
    ledger._opener = _http_failure(status, body)
    rig.run(10)
    ledger._opener = _http_failure(400, b'{"code":-2013}')
    rig.run(10)
    assert rig.holds == [True]
    rig.run(10)
    assert rig.holds == [True, False]


def test_venue_error_does_not_echo_response_text_or_signed_url() -> None:
    ledger = _ledger("binance_perpetual")
    ledger._opener = _http_failure(400, b'{"code":-1021,"msg":"private detail"}')
    with pytest.raises(BinanceVenueLedgerError) as caught:
        asyncio.run(ledger.order_standing(PERP, UUID_HEX))
    assert caught.value.code == -1021
    assert "private detail" not in str(caught.value)
    assert "signature=" not in str(caught.value)
    assert caught.value.__cause__ is None


def test_a_duplicate_status_cannot_turn_a_resting_order_into_a_closed_one() -> None:
    ledger = _ledger("binance_perpetual")
    venue_id = venue_client_order_id(UUID_HEX, futures=True)
    body = (
        f'{{"symbol":"BTCUSDT","clientOrderId":"{venue_id}",'
        '"executedQty":"0","status":"NEW","status":"CANCELED"}'
    ).encode()
    ledger._opener = NS(open=lambda *_args, **_kwargs: BytesIO(body))
    with pytest.raises(BinanceVenueLedgerError):
        asyncio.run(ledger.order_standing(PERP, UUID_HEX))
