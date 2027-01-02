"""What was missed while the runner was down is booked once, and only when all of it agrees.

The books are the real store and the facts the real outbox. The account is given: how it is
read is tested in ``test_binance_account_reader``.
"""

from __future__ import annotations

import json
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest

from custos.core.engine_lifecycle import LiveTakeoverRefused, LiveTakeoverUnavailable
from custos.core.order_reservation_boundary import fill_source_id, reservation_event_id
from custos.core.runner_fact import (
    RunnerFactAuthority,
    RunnerFactEmitter,
    RunnerStateAuthorityError,
)
from custos.core.runner_fact_producer import order_fill_facts
from custos.engines.nautilus.binance_account_reader import AccountReadingUnsettled, Reading
from custos.engines.nautilus.binance_ledger import venue_client_order_id
from custos.engines.nautilus.binance_position_takeover import BinancePositionTakeover
from custos.engines.nautilus.binance_rest import (
    BinanceRefused,
    BinanceTimeout,
    BinanceUnavailable,
    RestAnswer,
)
from custos.engines.nautilus.binance_takeover import (
    OrderOutcome,
    SymbolSettings,
    VenueAccount,
    VenueFill,
    VenueOpenOrder,
    VenuePosition,
    VenueTrade,
)
from tests.test_order_reservation import (
    INSTANCE_A,
    INSTANCE_B,
    POLICY_ID,
    RUNNER_ID,
    TENANT_ID,
    _store,
)

D = Decimal
PAIR, SYMBOL, INSTRUMENT = "BTC-USDT", "BTCUSDT", "BTCUSDT-PERP.BINANCE"
STRATEGY = "TripleFilter-000"
POSITION = f"{INSTRUMENT}-{STRATEGY}"
ENTRY = "11111111-1111-4111-8111-111111111111"
STOP = "22222222-2222-4222-8222-222222222222"
SPEC = {"connector": "binance_perpetual", "pairs": [PAIR], "leverage": 3}
AT = 1_798_000_000_000
AUTHORITY = RunnerFactAuthority(
    tenant_id=TENANT_ID,
    trading_mode="sandbox",
    runner_id=RUNNER_ID,
    deployment_instance_id=INSTANCE_A,
    # Not the spec of the store's placeholder command, which no history could be kept under.
    deployment_spec_id=UUID("40000000-0000-4000-8000-0000000000ff"),
    deployment_spec_digest="a" * 64,
    generation=1,
    strategy_id=UUID("50000000-0000-4000-8000-000000000001"),
    capability_version_id=UUID("60000000-0000-4000-8000-000000000001"),
    capability_version=1,
    capability_manifest_digest="d" * 64,
)
COMMAND = SimpleNamespace(deployment_instance_id=INSTANCE_A, trading_mode="live", generation=1)


REFUSED = BinanceRefused(429, -1003, RestAnswer({}, AT, AT, AT, 2_400), 45)


def venue_id(client_order_id: str) -> str:
    return venue_client_order_id(client_order_id, futures=True)


def executed(
    number: int, side: str, quantity: str, *, price: str = "100", at: int = AT
) -> VenueTrade:
    fill = VenueFill(
        trade_id=number,
        order_id=7_000 + number,
        side=side,
        price=D(price),
        quantity=D(quantity),
        fee=D("0.02"),
        fee_asset="USDT",
        realized_pnl=D("0"),
        maker=False,
        time_ms=at,
    )
    return VenueTrade(str(number), side, D(quantity), fill)


def ended(quantity: str, *trades: VenueTrade, order_type: str = "MARKET") -> OrderOutcome:
    filled = sum((row.quantity for row in trades), D(0))
    return OrderOutcome("over", filled, trades, order_type, D(quantity))


class Venue:
    """An account, and what it says of each order in each of the two places it keeps them."""

    def __init__(self, net: str, *, resting: tuple[str, ...] = ()) -> None:
        self.net, self.resting = net, resting
        self.ordinary: dict[str, OrderOutcome] = {}
        self.conditional: dict[str, OrderOutcome] = {}
        self.asked: list[tuple[str, str]] = []
        self.error: Exception | None = None
        self.later_net: str | None = None

    def account(self, symbols: tuple[str, ...]) -> Reading[VenueAccount]:
        assert symbols == (SYMBOL,)
        self.asked.append(("account", ""))
        if self.error is not None:
            raise self.error
        second = self.asked.count(("account", "")) > 1
        net = self.later_net if second and self.later_net is not None else self.net
        held = (VenuePosition(SYMBOL, "BOTH", D(net)),) if D(net) else ()
        orders = tuple(VenueOpenOrder(venue_id(o), SYMBOL, True) for o in self.resting)
        return Reading(
            VenueAccount(
                (("USDT", D("1000")),),
                held,
                orders,
                (SymbolSettings(SYMBOL, "ISOLATED", 3),),
                False,
                False,
            ),
            AT,
            AT,
            None,
        )

    def _answer(self, place: str, known: dict[str, OrderOutcome], symbol: str, name: str) -> Any:
        assert symbol == SYMBOL
        self.asked.append((place, name))
        by_venue_id = {venue_id(order): outcome for order, outcome in known.items()}
        return Reading(by_venue_id.get(name, OrderOutcome("unknown")), AT, AT, None)

    def order_outcome(self, symbol: str, name: str) -> Any:
        return self._answer("ordinary", self.ordinary, symbol, name)

    def conditional_order_outcome(self, symbol: str, name: str) -> Any:
        return self._answer("conditional", self.conditional, symbol, name)


class Books:
    """The deployment as the engine left it: an entry of 0.03 ordered, and its stop."""

    def __init__(self, path: Any, *, filled: str = "0", strategy: str | None = STRATEGY) -> None:
        self.store = _store(path)
        self.outbox = self.store._outbox
        self.emitter = RunnerFactEmitter(self.outbox, self.store._identity, lambda: None)
        self.entry_filled = D(0)
        if strategy is not None:
            self.store.remember_engine_strategy_sync(INSTANCE_A, strategy)
        self.store.reserve_order_notional_sync(
            event_id="reserve-entry",
            deployment_instance_id=INSTANCE_A,
            client_order_id=ENTRY,
            policy_id=POLICY_ID,
            requested_notional=D("3"),
        )
        self.remember(ENTRY, "long", "entry")
        if D(filled):
            self.fill(1, filled)
            self.remember(STOP, "sell", "protective_stop")

    def remember(self, order: str, direction: str, role: str) -> None:
        self.emitter.remember_order(
            deployment_instance_id=str(INSTANCE_A),
            client_order_id=order,
            direction=direction,
            order_role=role,
        )

    def fill(self, number: int, quantity: str) -> None:
        """Book the entry's execution as its event does when it arrives."""
        self.entry_filled += D(quantity)
        self.store.record_order_fill_sync(
            event_id=reservation_event_id(
                INSTANCE_A, "fill", fill_source_id("venue", str(number)), ENTRY
            ),
            deployment_instance_id=INSTANCE_A,
            client_order_id=ENTRY,
            fill_notional=D(quantity) * 100,
            fill_quantity=D(quantity),
            position_id=POSITION,
            instrument_id=INSTRUMENT,
            side="buy",
            leaves_quantity=D("0.03") - self.entry_filled,
        )

    async def settle(self, venue: Venue, spec: dict[str, Any] = SPEC) -> None:
        takeover = BinancePositionTakeover(
            store=self.store,
            emitter=self.emitter,
            authority_for=lambda _verified: AUTHORITY,
            reader_for=lambda _mode, _credential: venue,
            host=None,
            continue_release=None,
            logs=None,
            clock_ns=lambda: AT * 1_000_000,
        )
        await takeover.settle(
            verified=SimpleNamespace(command=COMMAND), runtime_spec=spec, credential={}
        )

    async def now(self) -> Any:
        return await self.store.load_takeover_books(INSTANCE_A)

    async def lots(self) -> list[tuple[str, str, Decimal]]:
        books = await self.now()
        return [(lot.position_id, lot.side.lower(), lot.quantity) for lot in books.lots]

    async def released(self) -> dict[str, bool]:
        return {order.client_order_id: order.released for order in (await self.now()).orders}

    def reserved(self) -> Decimal:
        return self.store.load_order_reservation_sync(INSTANCE_A, ENTRY).reserved_notional

    def facts(self) -> list[dict[str, Any]]:
        with self.outbox._connect() as connection:
            rows = connection.execute(
                "SELECT payload FROM runner_fact_outbox ORDER BY source_seq_start"
            ).fetchall()
        return [fact for row in rows for fact in json.loads(bytes(row[0]))["facts"]]

    def changes(self) -> tuple[int, int]:
        with self.outbox._connect() as connection:
            return tuple(
                connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                for table in ("runner_order_reservation_event", "runner_fact_outbox")
            )


@pytest.mark.asyncio
async def test_books_that_agree_are_left_as_they_are(tmp_path) -> None:
    books = Books(tmp_path / "state.sqlite3", filled="0.03")
    venue = Venue("0.03", resting=(STOP,))
    venue.ordinary[ENTRY] = ended("0.03", executed(1, "buy", "0.03"))
    venue.conditional[STOP] = OrderOutcome("resting")
    await books.settle(venue)

    assert await books.lots() == [(POSITION, "buy", D("0.03"))]
    assert await books.released() == {ENTRY: True, STOP: False}
    # Each order is looked for first where Binance keeps its kind.
    assert venue.asked[1:-1] == [("ordinary", venue_id(ENTRY)), ("conditional", venue_id(STOP))]
    # The entry's execution was booked, but the runner ended before it was signed.
    assert signed_trades(books) == ["1"]


def signed_trades(books: Books) -> list[str]:
    facts = books.facts()
    assert [fact["kind"] for fact in facts] == ["execution_fill", "fill", "fee"] * (len(facts) // 3)
    return [fact["venue_trade_id"] for fact in facts if fact["kind"] == "execution_fill"]


def entry_filled_while_down(books_filled: str = "0.01") -> Venue:
    venue = Venue("0.03", resting=() if books_filled == "0" else (STOP,))
    trades = [executed(1, "buy", "0.01"), executed(2, "buy", "0.02", at=AT + 1)]
    venue.ordinary[ENTRY] = ended("0.03", *trades)
    venue.conditional[STOP] = OrderOutcome("resting")
    return venue


@pytest.mark.asyncio
@pytest.mark.parametrize("before", ["0", "0.01"])
async def test_the_rest_of_an_entry_is_booked_and_signed_once(tmp_path, before: str) -> None:
    books = Books(tmp_path / "state.sqlite3", filled=before)
    venue = entry_filled_while_down(before)
    await books.settle(venue)

    # Also a first fill goes under the position the engine will name.
    assert sum(lot[2] for lot in await books.lots()) == D("0.03")
    assert {lot[:2] for lot in await books.lots()} == {(POSITION, "buy")}
    assert books.reserved() == 0
    assert (await books.released())[ENTRY]
    assert signed_trades(books) == ["1", "2"]
    assert books.facts()[3] == {
        "kind": "execution_fill",
        "event_id": books.facts()[3]["event_id"],
        "seq": 4,
        "venue": "BINANCE",
        "venue_trade_id": "2",
        "client_order_id": ENTRY,
        "venue_order_id": "7002",
        "instrument": INSTRUMENT,
        "side": "buy",
        "quantity": "0.02",
        "price": "100",
        "fee": "0.02",
        "currency": "USDT",
        "occurred_at": "2026-12-23T04:26:40.001Z",
    }

    settled = books.changes()
    await books.settle(venue)
    assert books.changes() == settled, "a second start finds nothing left to book"
    # The same execution arriving as an event after all changes nothing either.
    books.entry_filled = D("0.01")
    books.fill(2, "0.02")
    assert sum(lot[2] for lot in await books.lots()) == D("0.03")


@pytest.mark.asyncio
@pytest.mark.parametrize("sold", ["0.03", "0.02"])
async def test_a_stop_that_went_off_while_down_closes_what_it_closed(tmp_path, sold: str) -> None:
    books = Books(tmp_path / "state.sqlite3", filled="0.03")
    left = D("0.03") - D(sold)
    venue = Venue(str(left))
    venue.ordinary[ENTRY] = ended("0.03", executed(1, "buy", "0.03"))
    venue.conditional[STOP] = ended(
        "0.03",
        executed(5, "sell", "0.01", price="90", at=AT + 9),
        executed(6, "sell", str(D(sold) - D("0.01")), price="89", at=AT + 9),
        order_type="STOP_MARKET",
    )
    await books.settle(venue)

    assert sum((lot[2] for lot in await books.lots()), D(0)) == left
    assert signed_trades(books) == ["1", "5", "6"]
    assert {fact["order_type"] for fact in books.facts() if fact["kind"] == "fill"} == {
        "MARKET",
        "STOP_MARKET",
    }
    assert await books.released() == {ENTRY: True, STOP: True}
    settled = books.changes()
    await books.settle(venue)
    assert books.changes() == settled


@pytest.mark.asyncio
async def test_an_entry_and_its_stop_both_missed_are_booked_in_the_order_they_traded(
    tmp_path,
) -> None:
    books = Books(tmp_path / "state.sqlite3")
    books.remember(STOP, "sell", "protective_stop")
    venue = Venue("0")
    # The later order's trade has the lower number: only its time puts it second.
    venue.ordinary[ENTRY] = ended("0.03", executed(9, "buy", "0.03", at=AT))
    venue.conditional[STOP] = ended("0.03", executed(3, "sell", "0.03", at=AT + 1))
    await books.settle(venue)
    assert await books.lots() == []
    assert signed_trades(books) == ["9", "3"]


@pytest.mark.asyncio
async def test_an_entry_that_ended_unfilled_gives_back_what_it_reserved(tmp_path) -> None:
    books = Books(tmp_path / "state.sqlite3", filled="0.01")
    venue = Venue("0.01", resting=(STOP,))
    venue.ordinary[ENTRY] = ended("0.03", executed(1, "buy", "0.01"))
    venue.conditional[STOP] = OrderOutcome("resting")
    assert books.reserved() > 0
    await books.settle(venue)
    assert books.reserved() == 0
    assert await books.released() == {ENTRY: True, STOP: False}


@pytest.mark.asyncio
async def test_a_start_cut_short_is_finished_by_the_next(tmp_path) -> None:
    books = Books(tmp_path / "state.sqlite3", filled="0.01")
    venue = entry_filled_while_down()
    emit = books.emitter.emit_sync

    def ends(*_arguments: Any) -> None:
        raise SystemError("the process ends here")

    books.emitter.emit_sync = ends  # type: ignore[method-assign]
    with pytest.raises(SystemError):
        await books.settle(venue)
    assert sum(lot[2] for lot in await books.lots()) == D("0.03")
    assert not (await books.released())[ENTRY]

    books.emitter.emit_sync = emit  # type: ignore[method-assign]
    await books.settle(venue)
    assert signed_trades(books) == ["1", "2"]
    assert sum(lot[2] for lot in await books.lots()) == D("0.03")
    assert (await books.released())[ENTRY]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("difference", "code"),
    [
        ("traded_by_hand", "position_mismatch"),
        ("ordered_by_hand", "foreign_open_order"),
        ("order_unknown", "backfill_incomplete"),
        ("strategy_unknown", "backfill_incomplete"),
        ("two_pairs", "unsupported_takeover_scope"),
        ("leverage", "account_configuration_mismatch"),
    ],
)
async def test_a_difference_is_final_and_writes_nothing(tmp_path, difference, code) -> None:
    first = difference == "strategy_unknown"
    books = Books(
        tmp_path / "state.sqlite3",
        filled="0" if first else "0.01",
        strategy=None if first else STRATEGY,
    )
    venue, spec = entry_filled_while_down("0" if first else "0.01"), SPEC
    if difference == "traded_by_hand":
        venue.net = "0.05"
    elif difference == "ordered_by_hand":
        venue.resting += ("33333333-3333-4333-8333-333333333333",)
    elif difference == "order_unknown":
        del venue.conditional[STOP]
        venue.resting = ()
    elif difference == "two_pairs":
        spec = {**SPEC, "pairs": [PAIR, "ETH-USDT"]}
        venue.account = lambda _symbols: Venue("0.03", resting=(STOP,)).account((SYMBOL,))
    elif difference == "leverage":
        spec = {**SPEC, "leverage": 5}
    before = books.changes()
    with pytest.raises(LiveTakeoverRefused) as refused:
        await books.settle(venue, spec)
    assert refused.value.reason_code == f"live_takeover_refused:{code}"
    assert books.changes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "code", "wait"),
    [
        (BinanceTimeout("late", may_have_arrived=True), "venue_timeout", None),
        (BinanceUnavailable("down", may_have_arrived=False), "venue_unavailable", None),
        (AccountReadingUnsettled("still changing"), "account_changed_while_read", None),
        (REFUSED, "venue_refused_1003", 45.0),
    ],
)
async def test_a_reading_that_failed_can_be_asked_again(tmp_path, error, code, wait) -> None:
    books = Books(tmp_path / "state.sqlite3", filled="0.01")
    venue = entry_filled_while_down()
    venue.error = error
    before = books.changes()
    with pytest.raises(LiveTakeoverUnavailable) as unavailable:
        await books.settle(venue)
    assert unavailable.value.code.value == code
    assert unavailable.value.retry_after_secs == wait
    assert books.changes() == before


@pytest.mark.asyncio
async def test_an_account_that_moved_between_its_readings_is_asked_again(tmp_path) -> None:
    books = Books(tmp_path / "state.sqlite3", filled="0.01")
    venue = entry_filled_while_down()
    venue.later_net = "0.02"
    before = books.changes()
    with pytest.raises(LiveTakeoverUnavailable) as unavailable:
        await books.settle(venue)
    assert unavailable.value.code.value == "account_changed_while_read"
    assert books.changes() == before


@pytest.mark.asyncio
async def test_a_fill_beyond_the_policy_is_booked_and_the_rest_goes_on(tmp_path) -> None:
    books = Books(tmp_path / "state.sqlite3", filled="0.01")
    venue = Venue("0.03", resting=(STOP,))
    venue.ordinary[ENTRY] = ended(
        "0.03", executed(1, "buy", "0.01"), executed(2, "buy", "0.02", price="9000000")
    )
    venue.conditional[STOP] = OrderOutcome("resting")
    await books.settle(venue)
    assert sum(lot[2] for lot in await books.lots()) == D("0.03")
    assert signed_trades(books) == ["1", "2"]


@pytest.mark.asyncio
async def test_books_that_cannot_take_what_was_traded_end_the_deployment(tmp_path) -> None:
    books = Books(tmp_path / "state.sqlite3", filled="0.01")

    def cannot(**_fields: Any) -> None:
        raise RunnerStateAuthorityError("the reservation is gone")

    books.store.record_order_fill_sync = cannot  # type: ignore[method-assign]
    with pytest.raises(LiveTakeoverRefused) as refused:
        await books.settle(entry_filled_while_down())
    assert refused.value.reason_code == "live_takeover_refused:backfill_incomplete"
    assert books.facts() == []


@pytest.mark.asyncio
async def test_what_its_event_already_booked_and_signed_is_not_compared_with_the_reading(
    tmp_path,
) -> None:
    """The event and the later reading can word one trade differently. The first stands."""
    books = Books(tmp_path / "state.sqlite3", filled="0.03")
    venue = Venue("0.03", resting=(STOP,))
    venue.ordinary[ENTRY] = ended("0.03", executed(1, "buy", "0.03", price="100.0001"))
    venue.conditional[STOP] = OrderOutcome("resting")
    books.emitter.emit_sync(
        AUTHORITY,
        order_fill_facts(
            AUTHORITY,
            venue="BINANCE",
            currency="USDT",
            trade_id="1",
            client_order_id=ENTRY,
            venue_order_id="7001",
            instrument=INSTRUMENT,
            side="BUY",
            quantity="0.03",
            price="100",
            average_price="100",
            fee="0.02",
            fee_currency="USDT",
            order_type="LIMIT",
            liquidity="TAKER",
            occurred_at="2026-12-23T04:26:40Z",
        ),
    )
    before = books.changes()
    await books.settle(venue)
    assert books.changes() == before


@pytest.mark.asyncio
async def test_an_order_is_found_in_whichever_place_binance_keeps_it(tmp_path) -> None:
    """An entry can be a conditional order too."""
    books = Books(tmp_path / "state.sqlite3")
    venue = Venue("0.03")
    venue.conditional[ENTRY] = ended("0.03", executed(1, "buy", "0.03"))
    await books.settle(venue)
    assert await books.lots() == [(POSITION, "buy", D("0.03"))]


@pytest.mark.asyncio
async def test_a_position_goes_on_under_the_id_it_was_booked_under(tmp_path) -> None:
    books = Books(tmp_path / "state.sqlite3", filled="0.01")
    books.store.remember_engine_strategy_sync(INSTANCE_A, "Renamed-001")
    known = await books.now()
    assert known.engine_strategy_id == "Renamed-001"
    assert known.position_id(INSTRUMENT) == POSITION
    assert known.position_id("ETHUSDT-PERP.BINANCE") == "ETHUSDT-PERP.BINANCE-Renamed-001"
    # Another deployment on this runner has books of its own.
    other = await books.store.load_takeover_books(INSTANCE_B)
    assert (other.orders, other.lots, other.booked) == ((), (), frozenset())
    assert other.position_id(INSTRUMENT) is None


class Node:
    """The running engine and what the takeover asks of its host, in the order asked."""

    def __init__(self, *positions: tuple[tuple[str, str, Decimal], ...]) -> None:
        self.positions = list(positions)
        self.calls: list[str] = []
        self.identity = UUID("70000000-0000-4000-8000-000000000001")
        self.continuity: Exception | None = None
        self.signed: list[dict[str, Any]] = []
        self.signing: Exception | None = None

    def takeover_protection_confirmed(self, instance, confirmed):
        # These engine doubles only report positions. Coverage has its own host tests.
        return True

    def engine_positions(self, instance: str) -> tuple[tuple[str, str, Decimal], ...]:
        assert instance == str(INSTANCE_A)
        self.calls.append("positions")
        return self.positions.pop(0) if len(self.positions) > 1 else self.positions[0]

    async def continue_release(self, instance: UUID) -> UUID:
        assert instance == INSTANCE_A
        self.calls.append("continue")
        if self.continuity is not None:
            raise self.continuity
        return self.identity

    def enter_reduce_only(self, instance: str, identity: UUID) -> None:
        assert (instance, identity) == (str(INSTANCE_A), self.identity)
        self.calls.append("reduce_only")

    def finish_takeover(self, instance: str) -> None:
        assert instance == str(INSTANCE_A)
        self.calls.append("finish")

    def emit_sync(self, authority: RunnerFactAuthority, **fields: Any) -> None:
        assert authority == AUTHORITY
        self.calls.append(fields["message"])
        if self.signing is not None:
            raise self.signing
        self.signed.append(fields)

    async def wait(self, seconds: float) -> None:
        self.calls.append(f"wait:{seconds:g}")


def held(quantity: str, position: str = POSITION) -> tuple[tuple[str, str, Decimal], ...]:
    return ((position, INSTRUMENT, D(quantity)),) if D(quantity) else ()


def on_node(books: Books, venue: Venue, node: Node) -> BinancePositionTakeover:
    return BinancePositionTakeover(
        store=books.store,
        emitter=books.emitter,
        authority_for=lambda _verified: AUTHORITY,
        reader_for=lambda _mode, _credential: venue,
        host=node,
        continue_release=node.continue_release,
        logs=node,
        clock_ns=lambda: AT * 1_000_000,
        sleep=node.wait,
    )


VERIFIED = SimpleNamespace(command=COMMAND)
RUNNING = {"verified": VERIFIED, "runtime_spec": SPEC, "credential": {}}


def long_with_its_stop(tmp_path: Any) -> tuple[Books, Venue]:
    books = Books(tmp_path / "state.sqlite3", filled="0.03")
    venue = Venue("0.03", resting=(STOP,))
    venue.ordinary[ENTRY] = ended("0.03", executed(1, "buy", "0.03"))
    venue.conditional[STOP] = OrderOutcome("resting")
    return books, venue


@pytest.mark.asyncio
async def test_a_node_that_holds_what_the_account_does_is_taken_over(tmp_path) -> None:
    books, venue = long_with_its_stop(tmp_path)
    node = Node(held("0.03"))
    takeover = on_node(books, venue, node)
    await takeover.settle(**RUNNING)
    await takeover.begin(verified=VERIFIED, restart_count=2)
    await takeover.confirm(**RUNNING)
    # Reduce-only stands at the node's gate before anything lets its orders through.
    assert node.calls == ["live_takeover_started", "positions", "continue", "reduce_only"]
    await takeover.finish(verified=VERIFIED)
    assert node.calls[4:] == ["finish", "live_takeover_completed"]
    assert [(row["level"], row["structured_fields"]) for row in node.signed] == [
        ("INFO", {"restart_count": 2}),
        (
            "WARN",
            {
                "takeover_id": str(node.identity),
                "reduce_only": True,
                "positions": {SYMBOL: "0.03"},
            },
        ),
    ]


@pytest.mark.asyncio
async def test_an_engine_that_agrees_a_moment_later_is_enough(tmp_path) -> None:
    books, venue = long_with_its_stop(tmp_path)
    node = Node((), held("0.01"), held("0.03"))
    await on_node(books, venue, node).confirm(**RUNNING)
    assert node.calls == [
        *("positions", "wait:3", "positions", "wait:3", "positions"),
        *("continue", "reduce_only"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "position",
    [
        held("0"),
        held("0.02"),
        held("-0.03"),
        # The same quantity under a name no close would find the booked lots by.
        held("0.03", f"{INSTRUMENT}-EXTERNAL"),
    ],
)
async def test_an_engine_that_keeps_differing_ends_the_takeover(tmp_path, position) -> None:
    books, venue = long_with_its_stop(tmp_path)
    node = Node(position)
    with pytest.raises(LiveTakeoverRefused) as refused:
        await on_node(books, venue, node).confirm(**RUNNING)
    assert refused.value.code.value == "post_start_mismatch"
    assert node.calls.count("positions") == 3
    assert not {"continue", "reduce_only", "finish"} & set(node.calls)


@pytest.mark.asyncio
async def test_what_differs_now_is_asked_again_and_then_named(tmp_path) -> None:
    books, venue = long_with_its_stop(tmp_path)
    node = Node(held("0.01"), held("0.03"))
    assert await on_node(books, venue, node).differences(**RUNNING) == ()
    assert node.calls == ["positions", "wait:3", "positions"]

    node = Node(held("0.01"))
    (named,) = await on_node(books, venue, node).differences(**RUNNING)
    assert SYMBOL in named
    assert node.calls.count("positions") == 3
    # It only reads: nothing is let through, and nothing is entered or signed.
    assert set(node.calls) == {"positions", "wait:3"}

    node, venue.error = Node(held("0.03")), BinanceUnavailable("down", may_have_arrived=False)
    (named,) = await on_node(books, venue, node).differences(**RUNNING)
    assert "position" not in named and node.calls == ["wait:3", "wait:3"]


@pytest.mark.asyncio
async def test_a_short_is_compared_as_a_short(tmp_path) -> None:
    books, venue = long_with_its_stop(tmp_path)
    account = Venue("-0.03").account((SYMBOL,)).value

    async def short(_instance: UUID) -> Any:
        return SimpleNamespace(lots=[SimpleNamespace(**lot)])

    lot = {
        "position_id": POSITION,
        "instrument_id": INSTRUMENT,
        "side": "sell",
        "quantity": D("0.03"),
    }
    books.store.load_takeover_books = short
    for quantity, found in (("-0.03", ()), ("0.03", (f"post_start_mismatch:{SYMBOL}",))):
        takeover = on_node(books, venue, Node(held(quantity)))
        assert await takeover._compare_with_engine(INSTANCE_A, SPEC, account) == found


@pytest.mark.asyncio
@pytest.mark.parametrize("said_filled", ["0", "0.03"])
async def test_a_stop_that_fills_while_the_node_starts_is_booked_and_agreed(
    tmp_path, said_filled: str
) -> None:
    books, venue = long_with_its_stop(tmp_path)
    node = Node(held("0"))
    filled = ended("0.03", executed(9, "sell", "0.03", price="90"), order_type="STOP_MARKET")

    async def fills(seconds: float) -> None:
        # The position went first; its trade is listed one reading later.
        venue.conditional[STOP] = filled

    venue.net, venue.resting = "0", ()
    venue.conditional[STOP] = OrderOutcome("over", D(said_filled), (), "STOP_MARKET", D("0.03"))
    takeover = on_node(books, venue, node)
    takeover._sleep = fills
    await takeover.confirm(**RUNNING)
    assert await books.lots() == []
    assert signed_trades(books) == ["1", "9"]
    assert node.calls[-2:] == ["continue", "reduce_only"]


@pytest.mark.asyncio
async def test_an_account_changed_for_good_after_the_start_is_named_so(tmp_path) -> None:
    books, venue = long_with_its_stop(tmp_path)
    venue.net = "0.05"
    node = Node(held("0.03"))
    with pytest.raises(LiveTakeoverRefused) as refused:
        await on_node(books, venue, node).confirm(**RUNNING)
    assert refused.value.code.value == "post_start_mismatch"
    assert node.calls == ["wait:3", "wait:3"]


@pytest.mark.asyncio
async def test_an_order_nobody_recorded_is_not_looked_at_twice(tmp_path) -> None:
    books, venue = long_with_its_stop(tmp_path)
    venue.resting = (STOP, "33333333-3333-4333-8333-333333333333")
    node = Node(held("0.03"))
    with pytest.raises(LiveTakeoverRefused) as refused:
        await on_node(books, venue, node).confirm(**RUNNING)
    assert refused.value.code.value == "foreign_open_order"
    assert node.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "code"),
    [
        (TimeoutError(), "continuity_timeout"),
        (RunnerStateAuthorityError("no"), "continuity_unproven"),
    ],
)
async def test_a_release_that_cannot_go_on_leaves_the_node_closed(tmp_path, error, code) -> None:
    books, venue = long_with_its_stop(tmp_path)
    node = Node(held("0.03"))
    node.continuity = error
    with pytest.raises(LiveTakeoverRefused) as refused:
        await on_node(books, venue, node).confirm(**RUNNING)
    assert refused.value.code.value == code
    assert node.calls == ["positions", "continue"]


@pytest.mark.asyncio
async def test_a_running_node_is_not_ended_because_its_report_could_not_be_signed(
    tmp_path, capsys
) -> None:
    books, venue = long_with_its_stop(tmp_path)
    node = Node(held("0.03"))
    takeover = on_node(books, venue, node)
    await takeover.confirm(**RUNNING)
    node.signing = OSError("secret-path")
    await takeover.finish(verified=VERIFIED)
    assert "finish" in node.calls
    written = capsys.readouterr()
    assert "secret-path" not in written.out + written.err
    # Whereas a start that cannot be signed is no start.
    with pytest.raises(OSError):
        await takeover.begin(verified=VERIFIED, restart_count=0)
