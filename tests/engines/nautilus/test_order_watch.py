"""What a running deployment does about an order whose state it cannot account for.

The strategy's own cancel can be refused, an order can go unanswered, and the engine can
write down an answer the venue never gave. Each used to leave an order that can still fill
with nobody asking about it, while the next entry went out beside it.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace as NS

import pytest
from structlog.testing import capture_logs

pytest.importorskip("nautilus_trader")

from nautilus_trader.adapters.binance import (  # noqa: E402
    decode_binance_futures_client_order_id,
    decode_binance_spot_client_order_id,
)

from custos.engines.nautilus import binance_ledger  # noqa: E402
from custos.engines.nautilus import host as nautilus_host  # noqa: E402
from custos.engines.nautilus.binance_ledger import (  # noqa: E402
    BinanceVenueLedgerError,
    BinanceVenueLedgerSource,
    venue_client_order_id,
)
from custos.engines.nautilus.cancel_discipline import CancelDiscipline, PartitionGate  # noqa: E402
from custos.engines.nautilus.order_watch import OrderWatch, VenueOrderStanding  # noqa: E402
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

    def __init__(self, *, cancel_answer=UNCLASSIFIED, standing=None) -> None:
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
            lookup=None if standing is None else self._look_up,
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
async def test_the_hosts_hold_reaches_the_order_gate(host) -> None:  # noqa: F811
    held: list[bool] = []
    watch = host._new_order_watch(  # noqa: SLF001 - the wiring under test
        "instance",
        cache=NS(order=lambda _id: None),
        discipline=NS(),
        boundary=NS(hold_new_exposure=held.append),
        ledger=None,
    )
    watch.on_order_event(OrderRejected("entry-1", "INFLIGHT_TIMEOUT"))
    assert held == [True]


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


# What Binance says of one order


@pytest.mark.parametrize("client_order_id", [UUID_HEX, "550e8400-e29b-41d4-a716-446655440000"])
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
def test_only_binances_own_no_such_order_means_absent(monkeypatch, body, expected) -> None:
    def refuse(_self, _path, _parameters):
        error = BinanceVenueLedgerError("Binance HTTP 400")
        error.code = binance_ledger._error_code(body)  # noqa: SLF001 - what the reader sets
        raise error

    monkeypatch.setattr(BinanceVenueLedgerSource, "_signed_get", refuse)
    reading = _ledger("binance_perpetual").order_standing(PERP, UUID_HEX)
    if expected is None:
        with pytest.raises(BinanceVenueLedgerError):
            asyncio.run(reading)
    else:
        assert asyncio.run(reading) == expected
