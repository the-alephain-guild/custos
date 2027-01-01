"""How Binance's answers about one account, its orders and its rules are read."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from custos.engines.nautilus.binance_account_reader import (
    AccountReadingUnsettled,
    BestPrices,
    BinanceAccountReader,
    KeyPermissions,
    SymbolPosition,
    VenueClock,
)
from custos.engines.nautilus.binance_rest import (
    BinanceNotOffered,
    BinanceRefused,
    BinanceTimeout,
    BinanceUnavailable,
    RestAnswer,
)
from custos.engines.nautilus.binance_takeover import (
    OrderOutcome,
    SymbolSettings,
    VenueFill,
    VenueOpenOrder,
    VenuePosition,
    VenueTrade,
)

D = Decimal
BTC = "BTCUSDT"
DAY = 24 * 60 * 60 * 1000
MADE = 1_700_000_000_000


HISTORIES = {
    "/fapi/v1/userTrades": "time",
    "/fapi/v1/allOrders": "time",
    "/fapi/v1/allAlgoOrders": "createTime",
}


def stamped(number: int, payload: Any = None) -> RestAnswer:
    """The answer to the ``number``-th request of a venue."""
    return RestAnswer(payload, MADE + number * 1000, MADE + number, MADE + number * 10, number)


class Venue:
    """Answers by path; a trade list is filtered the way the venue filters it."""

    def __init__(self, trading_mode: str = "live", **answers: Any) -> None:
        self.trading_mode = trading_mode
        self.answers: dict[str, Any] = {
            "/fapi/v3/account": {
                "assets": [
                    {"asset": "USDT", "walletBalance": "100.50"},
                    {"asset": "BNB", "walletBalance": "0.00"},
                ],
                "positions": [
                    {"symbol": "ETHUSDT", "positionSide": "BOTH", "positionAmt": "0.000"},
                    {"symbol": BTC, "positionSide": "BOTH", "positionAmt": "-0.010"},
                ],
            },
            "/fapi/v1/accountConfig": {"multiAssetsMargin": False, "dualSidePosition": False},
            "/fapi/v1/openOrders": [{"clientOrderId": "entry", "symbol": BTC}],
            "/fapi/v1/openAlgoOrders": [{"clientAlgoId": "stop", "symbol": BTC}],
            "/fapi/v1/symbolConfig": [{"symbol": BTC, "marginType": "ISOLATED", "leverage": 3}],
            "/fapi/v1/userTrades": [],
        }
        self.answers.update({f"/fapi/v1/{name}": value for name, value in answers.items()})
        self.asked: list[tuple[str, dict[str, Any]]] = []
        self.unsigned: list[str] = []

    def get(self, path: str, parameters: Any, *, signed: bool = True) -> RestAnswer:
        self.asked.append((path, dict(parameters)))
        if not signed:
            self.unsigned.append(path)
        payload = self._payload(path, parameters)
        return stamped(len(self.asked), payload)

    def _payload(self, path: str, parameters: Any) -> Any:
        answer = self.answers[path]
        if isinstance(answer, Exception):
            raise answer
        if path in HISTORIES:
            span = parameters["endTime"] - parameters["startTime"]
            assert 0 <= span < 7 * DAY, "Binance refuses a longer span"
            found = [
                row
                for row in answer
                if parameters["startTime"] <= row[HISTORIES[path]] <= parameters["endTime"]
            ]
            return found[-parameters["limit"] :]
        return answer


def order(status: str = "FILLED", filled: str = "0.010", **changes: Any) -> dict[str, Any]:
    return {
        "symbol": BTC,
        "clientOrderId": "entry",
        "orderId": 77,
        "status": status,
        "side": "BUY",
        "positionSide": "BOTH",
        "type": "LIMIT",
        "timeInForce": "GTC",
        "reduceOnly": False,
        "price": "100.0",
        "avgPrice": "99.50",
        "origQty": "0.010",
        "executedQty": filled,
        "time": MADE,
        "updateTime": MADE + 5,
        **changes,
    }


def algo(status: str, actual: Any = "", **changes: Any) -> dict[str, Any]:
    return {
        "symbol": BTC,
        "clientAlgoId": "stop",
        "algoId": 5,
        "algoStatus": status,
        "actualOrderId": actual,
        "side": "SELL",
        "positionSide": "BOTH",
        "orderType": "STOP_MARKET",
        "reduceOnly": True,
        "closePosition": False,
        "triggerPrice": "90.0",
        "price": "0",
        "quantity": "0.010",
        "createTime": MADE,
        "updateTime": MADE + 5,
        **changes,
    }


def trade(number: int, quantity: str, at: int = MADE + 5, **changes: Any) -> dict[str, Any]:
    return {
        "symbol": BTC,
        "orderId": 77,
        "id": number,
        "side": "BUY",
        "price": "99.50",
        "qty": quantity,
        "commission": "0.0004",
        "commissionAsset": "USDT",
        "realizedPnl": "-0.10",
        "maker": False,
        "time": at,
        **changes,
    }


def refused(code: int) -> BinanceRefused:
    return BinanceRefused(400, code, stamped(1))


def outcome(venue: Venue) -> OrderOutcome:
    return BinanceAccountReader(venue).order_outcome(BTC, "entry").value


def conditional(venue: Venue) -> OrderOutcome:
    return BinanceAccountReader(venue).conditional_order_outcome(BTC, "stop").value


# ---- the account ---------------------------------------------------------------------


def test_one_reading_holds_the_whole_account() -> None:
    read = BinanceAccountReader(Venue()).account([BTC, BTC]).value

    assert read.assets == (("BNB", D("0.00")), ("USDT", D("100.50")))
    assert read.positions == (VenuePosition(BTC, "BOTH", D("-0.010")),)
    assert read.open_orders == (
        VenueOpenOrder("entry", BTC, False),
        VenueOpenOrder("stop", BTC, True),
    )
    assert read.settings == (SymbolSettings(BTC, "ISOLATED", 3),)
    assert (read.multi_assets_margin, read.dual_side_position) == (False, False)


def test_open_orders_are_asked_for_on_every_symbol() -> None:
    venue = Venue()

    BinanceAccountReader(venue).account([])

    assert venue.asked[2:] == [("/fapi/v1/openOrders", {}), ("/fapi/v1/openAlgoOrders", {})]


def test_two_readings_of_an_unchanged_account_are_equal_in_any_order() -> None:
    first, second = Venue(), Venue()
    first.answers["/fapi/v1/openOrders"] = [
        {"clientOrderId": "a", "symbol": BTC},
        {"clientOrderId": "b", "symbol": BTC},
    ]
    second.answers["/fapi/v1/openOrders"] = first.answers["/fapi/v1/openOrders"][::-1]
    account = second.answers["/fapi/v3/account"]
    account["assets"] = account["assets"][::-1]
    account["positions"] = [
        {"symbol": BTC, "positionSide": "LONG", "positionAmt": "1"},
        {"symbol": "ETHUSDT", "positionSide": "BOTH", "positionAmt": "1"},
    ]
    first.answers["/fapi/v3/account"]["positions"] = account["positions"][::-1]

    readings = [BinanceAccountReader(venue).account([BTC]).value for venue in (first, second)]
    assert readings[0] == readings[1]


@pytest.mark.parametrize(
    ("path", "answer"),
    [
        ("/fapi/v3/account", []),
        ("/fapi/v3/account", {"positions": []}),
        ("/fapi/v3/account", {"assets": []}),
        ("/fapi/v3/account", {"assets": [{"asset": "USDT"}], "positions": []}),
        (
            "/fapi/v3/account",
            {"assets": [{"asset": "USDT", "walletBalance": 1.5}], "positions": []},
        ),
        (
            "/fapi/v3/account",
            {"assets": [{"asset": "USDT", "walletBalance": "NaN"}], "positions": []},
        ),
        (
            "/fapi/v3/account",
            {"assets": [{"asset": "USDT", "walletBalance": "much"}], "positions": []},
        ),
        ("/fapi/v1/accountConfig", []),
        ("/fapi/v1/accountConfig", {"multiAssetsMargin": False}),
        ("/fapi/v1/accountConfig", {"multiAssetsMargin": "false", "dualSidePosition": False}),
        ("/fapi/v1/openOrders", {}),
        ("/fapi/v1/openOrders", ["entry"]),
        ("/fapi/v1/openOrders", [{"symbol": BTC}]),
        ("/fapi/v1/openAlgoOrders", [{"clientAlgoId": "", "symbol": BTC}]),
        ("/fapi/v1/symbolConfig", []),
        ("/fapi/v1/symbolConfig", [{"symbol": BTC, "marginType": "ISOLATED", "leverage": 3}] * 2),
        ("/fapi/v1/symbolConfig", [{"symbol": BTC, "marginType": "ISOLATED", "leverage": -3}]),
        ("/fapi/v1/symbolConfig", [{"symbol": "ETHUSDT", "marginType": "ISOLATED", "leverage": 3}]),
        ("/fapi/v1/symbolConfig", [{"symbol": BTC, "marginType": "ISOLATED", "leverage": "3"}]),
        ("/fapi/v1/symbolConfig", [{"symbol": BTC, "marginType": "ISOLATED", "leverage": True}]),
        ("/fapi/v1/symbolConfig", [{"symbol": BTC, "leverage": 3}]),
    ],
)
def test_an_answer_of_another_shape_is_an_error_and_not_an_empty_account(path, answer) -> None:
    venue = Venue()
    venue.answers[path] = answer

    with pytest.raises(BinanceUnavailable):
        BinanceAccountReader(venue).account([BTC])


# ---- an ordinary order ---------------------------------------------------------------


@pytest.mark.parametrize("status", ["NEW", "PARTIALLY_FILLED"])
def test_an_order_still_working_is_resting(status) -> None:
    assert outcome(Venue(order=order(status, "0"))) == OrderOutcome("resting")


@pytest.mark.parametrize(
    "status", ["FILLED", "CANCELED", "REJECTED", "EXPIRED", "EXPIRED_IN_MATCH"]
)
def test_an_order_that_ended_carries_its_trades(status) -> None:
    venue = Venue(order=order(status), userTrades=[trade(1, "0.004"), trade(2, "0.006")])

    assert outcome(venue) == OrderOutcome(
        "over", D("0.010"), (VenueTrade("1", "buy", D("0.004")), VenueTrade("2", "buy", D("0.006")))
    )


def test_an_order_carries_what_it_takes_to_book_its_trades() -> None:
    venue = Venue(order=order(), userTrades=[trade(1, "0.010")])
    found = outcome(venue)
    assert (found.order_type, found.quantity) == ("LIMIT", D("0.010"))
    assert found.trades[0].fill == VenueFill(
        trade_id=1,
        order_id=77,
        side="buy",
        price=D("99.50"),
        quantity=D("0.010"),
        fee=D("0.0004"),
        fee_asset="USDT",
        realized_pnl=D("-0.10"),
        maker=False,
        time_ms=MADE + 5,
    )


def test_a_sale_is_read_as_a_sale() -> None:
    found = outcome(Venue(order=order(), userTrades=[trade(1, "0.010", side="SELL")]))

    assert found.trades == (VenueTrade("1", "sell", D("0.010")),)


def test_no_trades_are_asked_for_when_nothing_was_filled() -> None:
    venue = Venue(order=order("CANCELED", "0.000"))

    assert outcome(venue).trades == ()
    assert [path for path, _ in venue.asked] == ["/fapi/v1/order"]


def test_an_order_the_venue_does_not_know_is_unknown() -> None:
    assert outcome(Venue(order=refused(-2013))) == OrderOutcome("unknown")


def test_any_other_refusal_is_not_an_unknown_order() -> None:
    with pytest.raises(BinanceRefused):
        outcome(Venue(order=refused(-1021)))


def test_trades_that_do_not_add_up_yet_are_read_again() -> None:
    with pytest.raises(AccountReadingUnsettled):
        outcome(Venue(order=order(), userTrades=[trade(1, "0.004")]))


def test_an_order_made_and_filled_in_one_moment_has_its_trade() -> None:
    venue = Venue(order=order(updateTime=MADE), userTrades=[trade(1, "0.010", MADE)])

    assert outcome(venue).trades == (VenueTrade("1", "buy", D("0.010")),)


def test_fills_weeks_apart_are_all_found() -> None:
    at = [MADE, MADE + 7 * DAY - 1, MADE + 7 * DAY, MADE + 20 * DAY]
    venue = Venue(
        order=order(filled="4", updateTime=at[-1]),
        userTrades=[trade(number, "1", moment) for number, moment in enumerate(at)],
    )

    assert [row.trade_id for row in outcome(venue).trades] == ["0", "1", "2", "3"]
    spans = sorted(
        (asked["startTime"], asked["endTime"])
        for path, asked in venue.asked
        if path == "/fapi/v1/userTrades"
    )
    assert spans[0][0] == MADE and spans[-1][1] == at[-1]
    assert all(later[0] == earlier[1] + 1 for earlier, later in zip(spans, spans[1:], strict=False))


@pytest.mark.parametrize(
    "changes",
    [
        {"symbol": "ETHUSDT"},
        {"clientOrderId": "another"},
        {"status": "PENDING_REVIEW"},
        {"status": None},
        {"executedQty": 0.01},
        {"orderId": "77"},
        {"time": None},
        {"updateTime": None},
    ],
)
def test_an_order_answer_that_does_not_fit_is_an_error(changes) -> None:
    with pytest.raises(BinanceUnavailable):
        outcome(Venue(order=order(**changes), userTrades=[trade(1, "0.010")]))


@pytest.mark.parametrize(
    "row",
    [
        trade(1, "0.010", symbol="ETHUSDT"),
        trade(1, "0.010", orderId=78),
        trade(1, "0.010", side="BOTH"),
        trade(1, "0.010", id="1"),
    ],
)
def test_a_trade_of_something_else_is_an_error(row) -> None:
    with pytest.raises(BinanceUnavailable):
        outcome(Venue(order=order(), userTrades=[row]))


def test_a_repeated_trade_is_an_error() -> None:
    with pytest.raises(BinanceUnavailable, match="repeated"):
        outcome(Venue(order=order(), userTrades=[trade(1, "0.005"), trade(1, "0.005")]))


def test_an_order_with_more_trades_than_a_page_has_all_of_them() -> None:
    rows = [trade(number, "0.00001", MADE + number // 2) for number in range(2500)]
    found = outcome(Venue(order=order(filled="0.025", updateTime=MADE + 1249), userTrades=rows))

    assert [row.trade_id for row in found.trades] == [str(number) for number in range(2500)]


def test_a_moment_with_a_full_page_is_not_taken_for_all_of_it() -> None:
    rows = [trade(number, "0.00001") for number in range(1000)]

    with pytest.raises(BinanceUnavailable, match="page"):
        outcome(Venue(order=order(), userTrades=rows))


# ---- a conditional order -------------------------------------------------------------


@pytest.mark.parametrize("nothing", ["", None, "0"])
def test_a_conditional_order_that_waits_is_resting(nothing) -> None:
    assert conditional(Venue(algoOrder=algo("NEW", nothing))) == OrderOutcome("resting")


@pytest.mark.parametrize("status", ["CANCELED", "EXPIRED", "REJECTED"])
def test_a_conditional_order_that_never_went_off_is_over(status) -> None:
    assert conditional(Venue(algoOrder=algo(status))) == OrderOutcome("over")


@pytest.mark.parametrize("status", ["TRIGGERING", "TRIGGERED", "FINISHED"])
def test_a_conditional_order_that_went_off_has_the_fills_of_what_it_placed(status) -> None:
    venue = Venue(
        algoOrder=algo(status, "77"), order=order(), userTrades=[trade(1, "0.010", side="SELL")]
    )

    assert conditional(venue) == OrderOutcome(
        "over", D("0.010"), (VenueTrade("1", "sell", D("0.010")),)
    )
    assert venue.asked[1] == ("/fapi/v1/order", {"symbol": BTC, "orderId": 77})


def test_what_it_placed_counts_even_if_the_conditional_order_reads_as_cancelled() -> None:
    venue = Venue(algoOrder=algo("CANCELED", "77"), order=order(), userTrades=[trade(1, "0.010")])

    assert conditional(venue).filled == D("0.010")


@pytest.mark.parametrize("status", ["TRIGGERING", "TRIGGERED", "FINISHED"])
def test_a_triggered_order_without_a_number_is_read_again(status) -> None:
    with pytest.raises(AccountReadingUnsettled):
        conditional(Venue(algoOrder=algo(status)))


def test_a_triggered_order_the_venue_cannot_find_is_read_again() -> None:
    with pytest.raises(AccountReadingUnsettled):
        conditional(Venue(algoOrder=algo("TRIGGERED", "77"), order=refused(-2013)))


def test_a_conditional_order_the_venue_does_not_know_is_unknown() -> None:
    assert conditional(Venue(algoOrder=refused(-2013))) == OrderOutcome("unknown")


@pytest.mark.parametrize(
    "row",
    [
        algo("NEW", clientAlgoId="another"),
        algo("NEW", symbol="ETHUSDT"),
        algo("PAUSED"),
        algo("TRIGGERED", 77),
        algo("TRIGGERED", "seventy-seven"),
        algo("TRIGGERED", "\N{FULLWIDTH DIGIT SEVEN}\N{FULLWIDTH DIGIT SEVEN}"),
    ],
)
def test_a_conditional_answer_that_does_not_fit_is_an_error(row) -> None:
    with pytest.raises(BinanceUnavailable):
        conditional(Venue(algoOrder=row, order=order(), userTrades=[trade(1, "0.010")]))


def test_a_triggered_order_with_another_number_is_an_error() -> None:
    with pytest.raises(BinanceUnavailable):
        conditional(Venue(algoOrder=algo("TRIGGERED", "78"), order=order()))


# ---- what the order probe asks for ----------------------------------------------------


def reader(venue: Venue) -> BinanceAccountReader:
    return BinanceAccountReader(venue)


def test_a_reading_says_when_it_held_and_what_it_cost() -> None:
    reading = reader(Venue()).account([BTC])

    # Five requests: Binance's time on the first, this host's and the weight on the last.
    assert reading.venue_time_ms == MADE + 1000
    assert (reading.read_at_ms, reading.used_weight) == (MADE + 50, 5)


@pytest.mark.parametrize("lookup", ["order", "conditional_order"])
def test_no_such_order_is_an_answer_with_its_time(lookup) -> None:
    reading = getattr(reader(Venue(order=refused(-2013), algoOrder=refused(-2013))), lookup)(
        BTC, "entry"
    )

    assert reading.value is None
    assert (reading.venue_time_ms, reading.read_at_ms) == (MADE + 1000, MADE + 10)
    assert reading.used_weight == 1


@pytest.mark.parametrize(
    "failure",
    [
        refused(-1021),
        refused(-2015),
        BinanceTimeout("late", may_have_arrived=True),
        BinanceUnavailable("broken"),
    ],
)
@pytest.mark.parametrize("lookup", ["order", "conditional_order"])
def test_a_failed_lookup_is_never_an_absent_order(lookup, failure) -> None:
    with pytest.raises(type(failure)) as raised:
        getattr(reader(Venue(order=failure, algoOrder=failure)), lookup)(BTC, "entry")

    assert raised.value is failure


def test_one_order_is_read_in_full() -> None:
    found = reader(Venue(order=order("PARTIALLY_FILLED", "0.004"))).order(BTC, "entry").value

    assert found is not None and found.resting
    assert (found.symbol, found.client_order_id, found.order_id) == (BTC, "entry", 77)
    assert (found.status, found.side, found.position_side) == ("PARTIALLY_FILLED", "buy", "BOTH")
    assert (found.order_type, found.time_in_force, found.reduce_only) == ("LIMIT", "GTC", False)
    assert (found.price, found.average_price) == (D("100.0"), D("99.50"))
    assert (found.quantity, found.filled) == (D("0.010"), D("0.004"))
    assert (found.created_ms, found.updated_ms) == (MADE, MADE + 5)


def test_one_conditional_order_is_read_in_full() -> None:
    venue = Venue(algoOrder=algo("TRIGGERED", "77"))
    found = reader(venue).conditional_order(BTC, "stop").value

    assert found is not None
    assert (found.symbol, found.client_order_id, found.algo_id) == (BTC, "stop", 5)
    assert (found.status, found.side, found.position_side) == ("TRIGGERED", "sell", "BOTH")
    assert (found.order_type, found.reduce_only) == ("STOP_MARKET", True)
    assert (found.close_position, found.placed_order_id) == (False, 77)
    assert (found.trigger_price, found.price, found.quantity) == (D("90.0"), D(0), D("0.010"))
    assert (found.created_ms, found.updated_ms) == (MADE, MADE + 5)


def test_the_orders_waiting_on_one_symbol() -> None:
    venue = Venue(openOrders=[order("NEW", "0")], openAlgoOrders=[algo("NEW")])
    found = reader(venue).working_orders(BTC).value

    assert [row.client_order_id for row in found.ordinary] == ["entry"]
    assert [row.client_order_id for row in found.conditional] == ["stop"]
    assert venue.asked == [
        ("/fapi/v1/openOrders", {"symbol": BTC}),
        ("/fapi/v1/openAlgoOrders", {"symbol": BTC}),
    ]


@pytest.mark.parametrize("field", ["openOrders", "openAlgoOrders"])
def test_an_order_of_another_symbol_is_an_error(field) -> None:
    rows = {"openOrders": [order("NEW", "0")], "openAlgoOrders": [algo("NEW")]}
    rows[field][0]["symbol"] = "ETHUSDT"

    with pytest.raises(BinanceUnavailable):
        reader(Venue(**rows)).working_orders(BTC)


def test_every_order_since_a_moment_is_found_whatever_became_of_it() -> None:
    at = [MADE - 1, MADE, MADE + 7 * DAY - 1, MADE + 7 * DAY, MADE + 15 * DAY, MADE + 15 * DAY + 1]
    venue = Venue(
        allOrders=[order("CANCELED", orderId=n, time=moment) for n, moment in enumerate(at)],
        allAlgoOrders=[algo("NEW", algoId=n, createTime=moment) for n, moment in enumerate(at)],
    )
    ordinary = reader(venue).orders_between(BTC, MADE, MADE + 15 * DAY).value
    conditional = reader(venue).conditional_orders_between(BTC, MADE, MADE + 15 * DAY).value

    assert [row.order_id for row in ordinary] == [1, 2, 3, 4]
    assert [row.algo_id for row in conditional] == [1, 2, 3, 4]


def test_a_history_over_no_span_is_a_mistake_of_the_caller() -> None:
    with pytest.raises(ValueError):
        reader(Venue()).orders_between(BTC, MADE + 1, MADE)


def test_the_fills_of_a_symbol_are_found_without_an_order_number() -> None:
    venue = Venue(
        userTrades=[
            trade(1, "0.004"),
            trade(2, "0.006", MADE + 8 * DAY, orderId=78, side="SELL"),
            trade(3, "0.001", MADE + 20 * DAY),
        ]
    )
    found = reader(venue).fills_between(BTC, MADE, MADE + 15 * DAY).value

    assert [(fill.trade_id, fill.order_id, fill.side) for fill in found] == [
        (1, 77, "buy"),
        (2, 78, "sell"),
    ]
    assert len(venue.asked) == 3
    for path, asked in venue.asked:
        assert path == "/fapi/v1/userTrades"
        assert set(asked) == {"symbol", "startTime", "endTime", "limit"}


def test_two_orders_that_met_each_other_are_two_fills() -> None:
    venue = Venue(userTrades=[trade(1, "0.004"), trade(1, "0.004", orderId=78, side="SELL")])

    assert [fill.order_id for fill in reader(venue).fills_between(BTC, MADE, MADE + DAY).value] == [
        77,
        78,
    ]


@pytest.mark.parametrize(
    "row",
    [trade(1, "0.004", symbol="ETHUSDT"), trade(1, "0.004", orderId=None)],
    ids=["another symbol", "no order"],
)
def test_a_fill_that_cannot_be_placed_is_refused(row) -> None:
    with pytest.raises(BinanceUnavailable):
        reader(Venue(userTrades=[row])).fills_between(BTC, MADE, MADE + DAY)


class Timed(Venue):
    """Each answer takes ``each`` seconds; keeps what each request was allowed."""

    def __init__(self, each: float, **answers: Any) -> None:
        super().__init__(**answers)
        self.each = each
        self.now = 100.0
        self.allowed: list[float] = []

    def get(
        self, path: str, parameters: Any, *, signed: bool = True, within_secs: float = -1
    ) -> RestAnswer:
        self.allowed.append(within_secs)
        self.now += self.each
        return super().get(path, parameters, signed=signed)


def test_a_reading_of_several_requests_ends_within_its_whole_time() -> None:
    venue = Timed(3, allOrders=[])
    timed = BinanceAccountReader(venue, whole_secs=7, monotonic=lambda: venue.now)
    with pytest.raises(BinanceTimeout) as raised:
        timed.orders_between(BTC, MADE, MADE + 60 * DAY)

    assert not raised.value.may_have_arrived
    assert venue.allowed == [7, 4, 1]

    # The next reading has the whole time again.
    assert timed.orders_between(BTC, MADE, MADE + DAY).value == ()
    assert venue.allowed == [7, 4, 1, 7]


def test_without_a_whole_time_a_reading_is_left_to_the_client() -> None:
    venue = Timed(1000, allOrders=[])
    reader(venue).orders_between(BTC, MADE, MADE + 60 * DAY)

    assert set(venue.allowed) == {-1}


@pytest.mark.parametrize("whole", [0, -1])
def test_a_whole_time_that_makes_no_sense_is_refused(whole) -> None:
    with pytest.raises(ValueError):
        BinanceAccountReader(Venue(), whole_secs=whole)


def test_the_fills_of_a_partly_filled_order() -> None:
    venue = Venue(userTrades=[trade(1, "0.004")])
    (fill,) = reader(venue).order_fills(BTC, 77, from_ms=MADE, to_ms=MADE + 9).value

    assert (fill.trade_id, fill.order_id, fill.side, fill.maker) == (1, 77, "buy", False)
    assert (fill.price, fill.quantity) == (D("99.50"), D("0.004"))
    assert (fill.fee, fill.fee_asset, fill.realized_pnl) == (D("0.0004"), "USDT", D("-0.10"))
    assert fill.time_ms == MADE + 5


def test_the_position_of_one_symbol_with_its_margin_settings() -> None:
    venue = Venue()
    venue.answers["/fapi/v3/positionRisk"] = [
        {"symbol": BTC, "positionSide": "BOTH", "positionAmt": "-0.010"}
    ]
    settings = SymbolSettings(BTC, "ISOLATED", 3)

    assert reader(venue).position(BTC).value == SymbolPosition(
        settings, (VenuePosition(BTC, "BOTH", D("-0.010")),)
    )
    venue.answers["/fapi/v3/positionRisk"] = []
    assert reader(venue).position(BTC).value == SymbolPosition(settings, ())
    venue.answers["/fapi/v3/positionRisk"] = [
        {"symbol": "ETHUSDT", "positionSide": "BOTH", "positionAmt": "0"}
    ]
    with pytest.raises(BinanceUnavailable):
        reader(venue).position(BTC)


def test_the_balance_free_for_a_new_order() -> None:
    venue = Venue()
    venue.answers["/fapi/v3/account"]["assets"] = [
        {"asset": "BNB", "availableBalance": "1"},
        {"asset": "USDT", "availableBalance": "40.25"},
    ]

    assert reader(venue).available_balance().value == D("40.25")
    assert reader(venue).available_balance("BNB").value == D("1")
    with pytest.raises(BinanceUnavailable):
        reader(venue).available_balance("USDC")


def test_the_clock_is_compared_at_the_middle_of_the_request() -> None:
    venue = Venue(time={"serverTime": MADE + 105})

    # Sent at MADE + 1 and answered at MADE + 10.
    assert reader(venue).clock().value == VenueClock(MADE + 105, 100, 5)
    assert venue.unsigned == ["/fapi/v1/time"]


RULES = {
    "PRICE_FILTER": {"tickSize": "0.10", "minPrice": "556.80", "maxPrice": "4529764"},
    "LOT_SIZE": {"stepSize": "0.001", "minQty": "0.002", "maxQty": "1000"},
    "MARKET_LOT_SIZE": {"stepSize": "0.003", "minQty": "0.004", "maxQty": "120"},
    "MIN_NOTIONAL": {"notional": "100"},
    "PERCENT_PRICE": {"multiplierUp": "1.0500", "multiplierDown": "0.9500"},
}


def listed(rules: dict[str, dict[str, str]], symbol: str = BTC) -> dict[str, Any]:
    filters = [{"filterType": name, **fields} for name, fields in rules.items()]
    return {"symbol": symbol, "status": "TRADING", "filters": filters}


def test_the_rules_of_one_symbol() -> None:
    venue = Venue(exchangeInfo={"symbols": [listed({}, "ETHUSDT"), listed(RULES)]})
    found = reader(venue).symbol_rules(BTC).value

    assert (found.symbol, found.status, found.tick_size) == (BTC, "TRADING", D("0.10"))
    assert (found.lowest_price, found.highest_price) == (D("556.80"), D("4529764"))
    assert found.quantity_step == D("0.001")
    assert (found.smallest_quantity, found.largest_quantity) == (D("0.002"), D("1000"))
    assert found.market_quantity_step == D("0.003")
    assert found.smallest_market_quantity == D("0.004")
    assert found.largest_market_quantity == D("120")
    assert found.smallest_notional == D("100")
    assert (found.buy_price_multiplier, found.sell_price_multiplier) == (D("1.05"), D("0.95"))
    assert venue.unsigned == ["/fapi/v1/exchangeInfo"]


@pytest.mark.parametrize(
    "answer",
    [
        *(
            {"symbols": [listed({key: value for key, value in RULES.items() if key != missing})]}
            for missing in RULES
        ),
        {"symbols": [listed(RULES | {"PRICE_FILTER": RULES["PRICE_FILTER"] | {"tickSize": "0"}})]},
        {"symbols": [listed(RULES), listed(RULES)]},
        {"symbols": [{**listed(RULES), "filters": listed(RULES)["filters"] * 2}]},
        {"symbols": []},
        {},
    ],
)
def test_a_rule_that_is_not_there_is_an_error(answer) -> None:
    with pytest.raises(BinanceUnavailable):
        reader(Venue(exchangeInfo=answer)).symbol_rules(BTC)


BOOK = {
    "symbol": BTC,
    "bidPrice": "99.9",
    "bidQty": "2",
    "askPrice": "100.1",
    "askQty": "3",
    "time": MADE,
}


def test_the_best_prices_and_the_mark_price() -> None:
    venue = Venue()
    venue.answers["/fapi/v1/ticker/bookTicker"] = BOOK
    venue.answers["/fapi/v1/premiumIndex"] = {"symbol": BTC, "markPrice": "100.05"}

    assert reader(venue).best_prices(BTC).value == BestPrices(
        D("99.9"), D(2), D("100.1"), D(3), MADE
    )
    assert reader(venue).mark_price(BTC).value == D("100.05")
    assert venue.asked == [
        ("/fapi/v1/ticker/bookTicker", {"symbol": BTC}),
        ("/fapi/v1/premiumIndex", {"symbol": BTC}),
    ]
    assert len(venue.unsigned) == 2


@pytest.mark.parametrize(
    "change", [{"symbol": "ETHUSDT"}, {"bidPrice": "0"}, {"askPrice": "0.0"}, {"time": None}]
)
def test_a_book_without_a_price_has_no_best_price(change) -> None:
    venue = Venue()
    venue.answers["/fapi/v1/ticker/bookTicker"] = BOOK | change

    with pytest.raises(BinanceUnavailable):
        reader(venue).best_prices(BTC)


def test_a_mark_price_of_another_symbol_is_an_error() -> None:
    venue = Venue(premiumIndex={"symbol": "ETHUSDT", "markPrice": "100.05"})

    with pytest.raises(BinanceUnavailable):
        reader(venue).mark_price(BTC)


@pytest.mark.parametrize("mode", ["testnet", "live"])
def test_the_uid_comes_from_the_spot_account(mode) -> None:
    venue = Venue(mode)
    venue.answers["/api/v3/account"] = {"uid": 354937868}

    assert reader(venue).account_uid().value == 354937868
    assert venue.asked == [("/api/v3/account", {"omitZeroBalances": "true"})]


@pytest.mark.parametrize(
    ("mode", "answer", "error"),
    [
        ("testnet", {}, BinanceNotOffered),
        ("live", {}, BinanceUnavailable),
        ("testnet", {"uid": "354937868"}, BinanceUnavailable),
        ("live", {"uid": 0}, BinanceUnavailable),
        ("live", {"uid": 354937868, "code": -2015}, BinanceUnavailable),
        ("live", {"uid": True}, BinanceUnavailable),
        ("live", {"uid": 2**53}, BinanceUnavailable),
    ],
)
def test_a_uid_that_is_not_there_is_never_made_up(mode, answer, error) -> None:
    venue = Venue(mode)
    venue.answers["/api/v3/account"] = answer

    with pytest.raises(error):
        reader(venue).account_uid()


GOOD_KEY = {
    "enableReading": True,
    "enableFutures": True,
    "ipRestrict": True,
    "enableWithdrawals": False,
    "enableInternalTransfer": False,
    "permitsUniversalTransfer": False,
    "enableSpotAndMarginTrading": False,
    "enableMargin": False,
    "enablePortfolioMarginTrading": False,
    "enableVanillaOptions": False,
    "enableFixApiTrade": False,
    "enableFixReadOnly": False,
}


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({}, KeyPermissions(True, False, False, True, ())),
        (
            {"enableWithdrawals": True},
            KeyPermissions(True, False, True, True, ("binance_key_withdrawals_enabled",)),
        ),
        (
            {"ipRestrict": False},
            KeyPermissions(True, False, False, False, ("binance_key_ip_unrestricted",)),
        ),
        (
            {"enableFutures": False, "enableSpotAndMarginTrading": True},
            KeyPermissions(
                False,
                True,
                False,
                True,
                ("binance_key_spot_and_margin_enabled", "binance_key_futures_disabled"),
            ),
        ),
    ],
)
def test_what_a_key_may_do(change, expected) -> None:
    venue = Venue()
    venue.answers["/sapi/v1/account/apiRestrictions"] = GOOD_KEY | change

    assert reader(venue).key_permissions().value == expected


@pytest.mark.parametrize(
    "field", ["enableFutures", "enableSpotAndMarginTrading", "enableWithdrawals", "ipRestrict"]
)
def test_a_permission_that_is_not_named_is_an_error(field) -> None:
    venue = Venue()
    venue.answers["/sapi/v1/account/apiRestrictions"] = {
        key: value for key, value in GOOD_KEY.items() if key != field
    }

    with pytest.raises(BinanceUnavailable):
        reader(venue).key_permissions()


def _recovery_income() -> dict[str, Any]:
    return {
        "time": MADE + 10,
        "incomeType": "REALIZED_PNL",
        "tranId": 9001,
        "symbol": "BTCUSDT",
        "tradeId": "77",
        "asset": "USDT",
        "income": "-480.00",
        "info": "private note not on the wire",
    }


def _recovery_venue() -> Venue:
    venue = Venue()
    venue.answers["/api/v3/account"] = {"uid": 123}
    venue.answers["/fapi/v1/time"] = {"serverTime": MADE + 10 * DAY}
    venue.answers["/fapi/v1/income"] = [_recovery_income()]
    return venue


def _statement(venue: Venue) -> str:
    return (
        reader(venue)
        .recovery_statement(
            trading_mode="live", account_uid=123, from_ms=MADE, through_ms=MADE + DAY
        )
        .value.statement
    )


def test_recovery_reads_again_for_each_decision_and_checks_the_account_twice() -> None:
    venue = _recovery_venue()
    first = _statement(venue)
    assert first == (
        "time,incomeType,income,asset,symbol,tranId,tradeId\n"
        "1700000000010,REALIZED_PNL,-480.00,USDT,BTCUSDT,9001,77\n"
    )
    venue.answers["/fapi/v1/income"][0]["tradeId"] = "78"
    assert _statement(venue).endswith(",9001,78\n")
    assert [path for path, _ in venue.asked] == [
        "/api/v3/account",
        "/fapi/v1/time",
        "/fapi/v1/income",
        "/api/v3/account",
    ] * 2
    assert venue.unsigned == ["/fapi/v1/time"] * 2


def test_recovery_rejects_a_changed_uid_and_never_reads_another_mode() -> None:
    class Changed(Venue):
        def _payload(self, path: str, parameters: Any) -> Any:
            if path == "/api/v3/account" and len(self.asked) > 1:
                return {"uid": 200}
            return super()._payload(path, parameters)

    venue = Changed()
    venue.answers.update(_recovery_venue().answers)
    with pytest.raises(BinanceUnavailable, match="account changed"):
        _statement(venue)
    venue = _recovery_venue()
    venue.answers["/api/v3/account"] = {"uid": 200}
    with pytest.raises(BinanceUnavailable, match="account mismatch"):
        _statement(venue)
    assert len(venue.asked) == 1
    demo = Venue("testnet")
    with pytest.raises(BinanceUnavailable):
        _statement(demo)
    assert not demo.asked


@pytest.mark.parametrize(
    "change",
    [
        {"tradeId": True},
        {"incomeType": "UNKNOWN"},
        {"tranId": -1},
        {"time": MADE - 1},
        {"time": MADE + DAY + 1},
        {"income": "NaN"},
    ],
)
def test_recovery_rejects_unaccounted_income(change: dict[str, Any]) -> None:
    venue = _recovery_venue()
    venue.answers["/fapi/v1/income"][0].update(change)
    with pytest.raises(BinanceUnavailable):
        _statement(venue)


def test_recovery_empty_future_and_expired_windows_do_not_prove_coverage() -> None:
    venue = _recovery_venue()
    venue.answers["/fapi/v1/income"] = []
    with pytest.raises(AccountReadingUnsettled):
        _statement(venue)
    for now in (MADE + DAY, MADE + 100 * DAY):
        venue.answers["/fapi/v1/time"] = {"serverTime": now}
        with pytest.raises(AccountReadingUnsettled):
            _statement(venue)


def test_recovery_splits_income_windows_and_rejects_duplicate_identifiers_across_them() -> None:
    class Split(Venue):
        repeated: bool = False

        def _payload(self, path: str, parameters: Any) -> Any:
            if path == "/fapi/v1/income":
                assert parameters["endTime"] - parameters["startTime"] < 7 * DAY
                row = _recovery_income()
                if parameters["startTime"] > MADE:
                    row.update(time=MADE + 7 * DAY, tranId=9001 if self.repeated else 9002)
                return [row]
            return super()._payload(path, parameters)

    venue = Split()
    venue.answers.update(_recovery_venue().answers)

    def load_statement() -> str:
        return (
            reader(venue)
            .recovery_statement(
                trading_mode="live", account_uid=123, from_ms=MADE, through_ms=MADE + 9 * DAY
            )
            .value.statement
        )

    assert load_statement().count("REALIZED_PNL") == 2
    venue.repeated = True
    with pytest.raises(BinanceUnavailable):
        load_statement()


@pytest.mark.parametrize("status", [401, 418, 429])
def test_order_absence_requires_a_matching_http_status(status):
    with pytest.raises(BinanceRefused):
        outcome(Venue(order=BinanceRefused(status, -2013, stamped(1))))


def test_a_successful_order_must_not_carry_a_refusal():
    with pytest.raises(BinanceUnavailable):
        outcome(Venue(order=order("CANCELED", "0.000") | {"code": -2013}))
