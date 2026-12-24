"""How Binance's answers about one USD-M account and its orders are read."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from custos.engines.nautilus.binance_account_reader import (
    AccountReadingUnsettled,
    BinanceAccountReader,
)
from custos.engines.nautilus.binance_ledger import (
    BinanceVenueLedgerError,
    BinanceVenueLedgerSource,
)
from custos.engines.nautilus.binance_takeover import (
    OrderOutcome,
    SymbolSettings,
    VenueOpenOrder,
    VenuePosition,
    VenueTrade,
)

D = Decimal
BTC = "BTCUSDT"
DAY = 24 * 60 * 60 * 1000
MADE = 1_700_000_000_000


class Venue:
    """Answers by path; a trade list is filtered the way the venue filters it."""

    futures = True

    def __init__(self, **answers: Any) -> None:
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

    def signed_read(self, path: str, parameters: Any) -> Any:
        self.asked.append((path, dict(parameters)))
        answer = self.answers[path]
        if isinstance(answer, Exception):
            raise answer
        if path == "/fapi/v1/userTrades":
            span = parameters["endTime"] - parameters["startTime"]
            assert 0 <= span < 7 * DAY, "Binance refuses a longer span"
            return [
                row
                for row in answer
                if not isinstance(row, dict)
                or parameters["startTime"] <= row["time"] <= parameters["endTime"]
            ]
        return answer

    def server_time_ms(self) -> int:
        return MADE


def order(status: str = "FILLED", filled: str = "0.010", **changes: Any) -> dict[str, Any]:
    return {
        "symbol": BTC,
        "clientOrderId": "entry",
        "orderId": 77,
        "status": status,
        "executedQty": filled,
        "time": MADE,
        "updateTime": MADE + 5,
        **changes,
    }


def algo(status: str, actual: Any = "", **changes: Any) -> dict[str, Any]:
    return {
        "symbol": BTC,
        "clientAlgoId": "stop",
        "algoStatus": status,
        "actualOrderId": actual,
        **changes,
    }


def trade(number: int, quantity: str, at: int = MADE + 5, **changes: Any) -> dict[str, Any]:
    return {
        "symbol": BTC,
        "orderId": 77,
        "id": number,
        "side": "BUY",
        "qty": quantity,
        "time": at,
        **changes,
    }


def refused(code: int) -> BinanceVenueLedgerError:
    error = BinanceVenueLedgerError(f"Binance HTTP 400: {code}")
    error.code = code
    return error


def outcome(venue: Venue) -> OrderOutcome:
    return BinanceAccountReader(venue).order_outcome(BTC, "entry")


def conditional(venue: Venue) -> OrderOutcome:
    return BinanceAccountReader(venue).conditional_order_outcome(BTC, "stop")


# ---- the account ---------------------------------------------------------------------


def test_one_reading_holds_the_whole_account() -> None:
    read = BinanceAccountReader(Venue()).account([BTC, BTC])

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

    BinanceAccountReader(venue).open_orders()

    assert venue.asked == [("/fapi/v1/openOrders", {}), ("/fapi/v1/openAlgoOrders", {})]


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

    assert BinanceAccountReader(first).account([BTC]) == BinanceAccountReader(second).account([BTC])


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

    with pytest.raises(BinanceVenueLedgerError):
        BinanceAccountReader(venue).account([BTC])


def test_a_spot_key_is_refused_before_anything_is_asked() -> None:
    venue = Venue()
    venue.futures = False

    with pytest.raises(BinanceVenueLedgerError):
        BinanceAccountReader(venue)

    assert venue.asked == []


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
    with pytest.raises(BinanceVenueLedgerError):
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
    spans = [
        (asked["startTime"], asked["endTime"])
        for path, asked in venue.asked
        if path == "/fapi/v1/userTrades"
    ]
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
    with pytest.raises(BinanceVenueLedgerError):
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
    with pytest.raises(BinanceVenueLedgerError):
        outcome(Venue(order=order(), userTrades=[row]))


def test_a_repeated_trade_is_an_error() -> None:
    with pytest.raises(BinanceVenueLedgerError, match="repeated"):
        outcome(Venue(order=order(), userTrades=[trade(1, "0.005"), trade(1, "0.005")]))


def test_a_full_page_of_trades_is_not_taken_for_all_of_them() -> None:
    rows = [trade(number, "0.00001") for number in range(1000)]

    with pytest.raises(BinanceVenueLedgerError, match="page"):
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
    with pytest.raises(BinanceVenueLedgerError):
        conditional(Venue(algoOrder=row, order=order(), userTrades=[trade(1, "0.010")]))


def test_a_triggered_order_with_another_number_is_an_error() -> None:
    with pytest.raises(BinanceVenueLedgerError):
        conditional(Venue(algoOrder=algo("TRIGGERED", "78"), order=order()))


# ---- on the deployment's own source --------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "host"), [("testnet", "demo-fapi.binance.com"), ("live", "fapi.binance.com")]
)
def test_it_reads_through_the_deployments_source_in_either_mode(monkeypatch, mode, host) -> None:
    source = BinanceVenueLedgerSource(
        spec={"trading_mode": mode, "connector": "binance_perpetual", "pairs": ["BTC-USDT"]},
        credential={"api_key": "key", "api_secret": "secret"},
    )
    venue, urls = Venue(), []

    def answer(self, url, *, headers):
        urls.append(url)
        assert headers["X-MBX-APIKEY"] == "key"
        return venue.answers["/" + url.split("/", 3)[3].split("?")[0]]

    monkeypatch.setattr(BinanceVenueLedgerSource, "_request_json", answer)

    assert BinanceAccountReader(source).account([BTC]).net(BTC) == D("-0.010")
    assert len(urls) == 5
    assert all(url.startswith(f"https://{host}/") and "signature=" in url for url in urls)


def test_a_spot_source_is_refused() -> None:
    source = BinanceVenueLedgerSource(
        spec={"trading_mode": "testnet", "connector": "binance", "pairs": ["BTC-USDT"]},
        credential={"api_key": "key", "api_secret": "secret"},
    )

    with pytest.raises(BinanceVenueLedgerError):
        BinanceAccountReader(source)
