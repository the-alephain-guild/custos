"""Whether a restarted deployment may take its Binance position over again."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal, localcontext

import pytest

from custos.engines.nautilus.binance_takeover import (
    DeploymentRecord,
    OrderOutcome,
    RecordedLot,
    RecordedOrder,
    SymbolSettings,
    TakeoverInputError,
    VenueAccount,
    VenueOpenOrder,
    VenuePosition,
    VenueTrade,
    check_after_start,
    decide_takeover,
)

D = Decimal
BTC = "BTCUSDT"
STOP = RecordedOrder("stop-1", BTC, "sell")
ENTRY = RecordedOrder("entry-1", BTC, "buy")
RESTING = OrderOutcome("resting")


def account(quantity="0.010", *, orders=(STOP,), **changes):
    positions = (VenuePosition(BTC, "BOTH", D(quantity)),) if D(quantity) else ()
    return replace(
        VenueAccount(
            assets=(("USDT", D("9876.54")),),
            positions=positions,
            open_orders=tuple(VenueOpenOrder(o.venue_id, o.symbol, True) for o in orders),
            settings=(SymbolSettings(BTC, "ISOLATED", 3),),
            multi_assets_margin=False,
            dual_side_position=False,
        ),
        **changes,
    )


def record(*lots, orders=(STOP,), symbols=(BTC,)):
    return DeploymentRecord(
        symbols=symbols,
        settlement_currency="USDT",
        leverage=3,
        lots=lots or (RecordedLot(BTC, "buy", D("0.01")),),
        orders=orders,
    )


def decide(known, venue, outcomes=None, *, after=None, booked=()):
    return decide_takeover(
        known,
        venue,
        {"stop-1": RESTING} if outcomes is None else outcomes,
        venue if after is None else after,
        is_recorded=lambda _order, trade: trade.trade_id in booked,
    )


def codes(decision):
    return [(finding.code, finding.subject) for finding in decision.findings]


def test_an_unchanged_position_with_its_stop_is_taken_over():
    decision = decide(record(), account())
    assert decision.accepted
    assert decision.code is None
    assert decision.missed == ()


def test_a_flat_deployment_with_a_flat_account_is_taken_over():
    flat = replace(record(orders=()), lots=())
    assert decide(flat, account("0", orders=()), {}).accepted


@pytest.mark.parametrize("venue", ["0.020", "0.0100000001", "0.009999999", "-0.010", "0"])
def test_any_difference_in_the_position_is_a_mismatch(venue):
    decision = decide(record(), account(venue))
    assert not decision.accepted
    assert codes(decision) == [("position_mismatch", BTC)]


def test_a_difference_below_the_default_precision_is_still_a_difference():
    lots = (
        RecordedLot(BTC, "buy", D("12345678901234567890.1234567")),
        RecordedLot(BTC, "buy", D("0.0000000004")),
    )
    held = "12345678901234567890.1234567004"
    assert decide(record(*lots), account(held)).accepted
    assert decide(record(*lots), account(held[:-4])).code == "position_mismatch"
    with localcontext() as context:
        context.prec = 5
        assert decide(record(*lots), account(held[:-4])).code == "position_mismatch"
        short = (RecordedLot(BTC, "sell", D("1.234567")),)
        assert decide(record(*short), account("-1.234567")).accepted
        assert decide(record(*short), account("-1.2346")).code == "position_mismatch"


def test_a_short_position_is_compared_with_its_sign():
    assert decide(record(RecordedLot(BTC, "sell", D("0.01"))), account("-0.01")).accepted


def filled(quantity, *trades):
    return OrderOutcome("over", D(quantity), tuple(trades))


def test_a_stop_that_filled_while_the_runner_was_down_is_reported_and_explains_the_flat_account():
    trades = (VenueTrade("7", "sell", D("0.004")), VenueTrade("8", "sell", D("0.006")))
    decision = decide(record(), account("0", orders=()), {"stop-1": filled("0.010", *trades)})
    assert decision.accepted
    assert [(item.order, item.trade) for item in decision.missed] == [
        (STOP, trades[0]),
        (STOP, trades[1]),
    ]


def test_only_the_fills_not_yet_booked_are_reported():
    trades = (VenueTrade("7", "sell", D("0.004")), VenueTrade("8", "sell", D("0.006")))
    known = record(RecordedLot(BTC, "buy", D("0.006")), orders=(STOP,))
    decision = decide(
        known,
        account("0", orders=()),
        {"stop-1": filled("0.010", *trades)},
        booked={"7"},
    )
    assert decision.accepted
    assert [item.trade.trade_id for item in decision.missed] == ["8"]


def test_an_entry_that_filled_after_the_crash_opens_the_position_it_explains():
    known = replace(record(orders=(ENTRY,)), lots=())
    outcome = {"entry-1": filled("0.010", VenueTrade("1", "buy", D("0.010")))}
    decision = decide(known, account(orders=()), outcome)
    assert decision.accepted
    assert [item.trade.trade_id for item in decision.missed] == ["1"]


@pytest.mark.parametrize("booked", [(), ("7",)])
def test_two_orders_cannot_claim_the_same_trade_even_when_flat(booked):
    known = replace(record(orders=(ENTRY, STOP)), lots=())
    outcomes = {
        "entry-1": filled("0.010", VenueTrade("7", "buy", D("0.010"))),
        "stop-1": filled("0.010", VenueTrade("7", "sell", D("0.010"))),
    }
    decision = decide(known, account("0", orders=()), outcomes, booked=booked)
    assert codes(decision) == [("backfill_incomplete", "stop-1")]
    assert decision.missed == ()


def test_a_partly_filled_order_that_still_rests_reports_its_fills():
    known = replace(record(orders=(ENTRY,)), lots=())
    outcome = OrderOutcome("resting", D("0.004"), (VenueTrade("1", "buy", D("0.004")),))
    decision = decide(known, account("0.004", orders=(ENTRY,)), {"entry-1": outcome})
    assert decision.accepted
    assert len(decision.missed) == 1


@pytest.mark.parametrize(
    "outcome",
    [
        None,
        OrderOutcome("unknown"),
        # The venue counts more than its trades add up to, and less.
        filled("0.010", VenueTrade("7", "sell", D("0.004"))),
        filled("0", VenueTrade("7", "sell", D("0.004"))),
        # A fill on the wrong side is not this order's.
        filled("0.010", VenueTrade("7", "buy", D("0.010"))),
    ],
)
def test_an_order_whose_end_cannot_be_shown_is_an_incomplete_backfill(outcome):
    outcomes = {} if outcome is None else {"stop-1": outcome}
    decision = decide(record(), account("0", orders=()), outcomes)
    # The position is not blamed as well: its sum lacks a fill nobody could show.
    assert codes(decision) == [("backfill_incomplete", "stop-1")]
    assert decision.missed == ()


def test_a_booked_fill_the_venue_does_not_show_leaves_the_position_unexplained():
    known = record(RecordedLot(BTC, "buy", D("0.006")))
    assert codes(decide(known, account())) == [("position_mismatch", BTC)]


def test_an_order_whose_end_was_reported_may_be_forgotten_by_the_venue():
    ended = replace(STOP, released=True)
    assert decide(
        record(orders=(ended,)), account(orders=()), {"stop-1": OrderOutcome("unknown")}
    ).accepted
    # Not looked up is not the same as not known.
    assert decide(record(orders=(ended,)), account(orders=()), {}).code == "backfill_incomplete"


def test_a_late_fill_of_an_order_whose_end_was_reported_is_booked():
    ended = replace(STOP, released=True)
    late = filled("0.004", VenueTrade("7", "sell", D("0.004")))
    decision = decide(record(orders=(ended,)), account("0.006", orders=()), {"stop-1": late})
    assert decision.accepted
    assert [item.order for item in decision.missed] == [ended]


@pytest.mark.parametrize(
    "order",
    [
        VenueOpenOrder("by-hand", BTC, False),
        VenueOpenOrder("by-hand", BTC, True),
        VenueOpenOrder(None, BTC, False),
        VenueOpenOrder("stop-1", "ETHUSDT", True),
        VenueOpenOrder("by-hand", "ETHUSDT", False),
    ],
)
def test_an_open_order_this_deployment_did_not_place_is_foreign(order):
    venue = account()
    venue = replace(venue, open_orders=(*venue.open_orders, order))
    assert codes(decide(record(), venue)) == [("foreign_open_order", order.venue_id or BTC)]


@pytest.mark.parametrize(
    ("changes", "subject"),
    [
        ({"multi_assets_margin": True}, "multi_assets_margin"),
        ({"dual_side_position": True}, "position_mode"),
        ({"assets": (("USDT", D(1)), ("BNB", D("0.01")))}, "BNB"),
        ({"assets": (("USDT", D(1)), ("USDC", D("-0.01")))}, "USDC"),
        ({"settings": (SymbolSettings(BTC, "ISOLATED", 5),)}, f"leverage:{BTC}"),
        ({"settings": (SymbolSettings(BTC, "ISOLATED", 2),)}, f"leverage:{BTC}"),
        ({"settings": (SymbolSettings(BTC, "CROSSED", 3),)}, f"margin_type:{BTC}"),
    ],
)
def test_an_account_set_up_otherwise_is_a_configuration_mismatch(changes, subject):
    assert codes(decide(record(), account(**changes))) == [
        ("account_configuration_mismatch", subject)
    ]


def test_a_position_kept_per_side_is_a_configuration_mismatch():
    venue = account(positions=(VenuePosition(BTC, "LONG", D("0.010")),))
    assert decide(record(), venue).code == "account_configuration_mismatch"


def test_settings_the_venue_did_not_report_are_a_configuration_mismatch():
    assert decide(record(), account(settings=())).code == "account_configuration_mismatch"


def test_an_asset_held_at_zero_does_not_count():
    assert decide(record(), account(assets=(("USDT", D(1)), ("BNB", D("0.00"))))).accepted


def test_a_position_in_another_instrument_is_not_authorized():
    venue = account()
    venue = replace(venue, positions=(*venue.positions, VenuePosition("ETHUSDT", "BOTH", D("-1"))))
    assert codes(decide(record(), venue)) == [("unauthorized_instrument_position", "ETHUSDT")]


def test_a_deployment_without_an_instrument_is_unsupported():
    known = DeploymentRecord((), "USDT", 3, (), ())
    decision = decide(known, account("0", orders=(), settings=()), {})
    assert decision.code == "unsupported_takeover_scope"


@pytest.mark.parametrize("symbols", [(), (BTC, "ETHUSDT")])
def test_a_deployment_must_trade_exactly_one_instrument(symbols):
    settings = tuple(SymbolSettings(symbol, "ISOLATED", 3) for symbol in symbols)
    decision = decide(record(symbols=symbols), account(settings=settings))
    assert decision.code == "unsupported_takeover_scope"


@pytest.mark.parametrize(
    "known",
    [
        record(RecordedLot("ETHUSDT", "buy", D(1)), RecordedLot(BTC, "buy", D("0.01"))),
        record(orders=(STOP, RecordedOrder("eth-1", "ETHUSDT", "buy"))),
    ],
)
def test_a_record_outside_the_instrument_is_unsupported(known):
    decision = decide(known, account(), {"stop-1": RESTING, "eth-1": OrderOutcome("over")})
    assert decision.code == "unsupported_takeover_scope"


def test_the_most_basic_finding_gives_the_code_and_every_finding_is_kept():
    venue = account("0.020", multi_assets_margin=True)
    venue = replace(venue, open_orders=(*venue.open_orders, VenueOpenOrder("x", BTC, False)))
    assert codes(decide(record(), venue)) == [
        ("account_configuration_mismatch", "multi_assets_margin"),
        ("foreign_open_order", "x"),
        ("position_mismatch", BTC),
    ]


def test_an_account_that_moved_during_the_reading_is_read_again_not_refused():
    # The stop triggered after the first reading: neither reading proves anything alone.
    decision = decide(record(), account(), after=account("0", orders=()))
    assert decision.unsettled
    assert not decision.accepted
    assert decision.findings == ()


def test_a_second_reading_that_fits_does_not_make_up_for_the_first():
    decision = decide(record(), account("0.005"), after=account())
    assert decision.unsettled
    assert not decision.accepted


@pytest.mark.parametrize(
    ("venue", "outcome"),
    [
        (account(orders=()), RESTING),
        (account(), filled("0")),
    ],
)
def test_two_answers_about_one_order_that_disagree_are_read_again(venue, outcome):
    decision = decide(record(), venue, {"stop-1": outcome})
    assert decision.unsettled
    assert not decision.accepted


def test_findings_never_come_with_fills_to_book():
    outcome = filled("0.010", VenueTrade("7", "sell", D("0.010")))
    decision = decide(record(), account("0.005", orders=()), {"stop-1": outcome})
    assert decision.code == "position_mismatch"
    assert decision.missed == ()


@pytest.mark.parametrize(
    "build",
    [
        lambda: VenuePosition(BTC, "BOTH", 0.01),
        lambda: VenuePosition(BTC, "BOTH", D("NaN")),
        lambda: VenueTrade("1", "BUY", D(1)),
        lambda: VenueTrade("1", "buy", D(0)),
        lambda: RecordedLot(BTC, "buy", D(-1)),
        lambda: RecordedOrder("a", BTC, "long"),
        lambda: OrderOutcome("over", D(-1)),
        lambda: OrderOutcome("gone"),
        lambda: OrderOutcome("over", D(2), (VenueTrade("1", "buy", D(1)),) * 2),
        lambda: account(assets=(("USDT", D("Infinity")),)),
        lambda: decide(record(orders=(STOP, STOP)), account()),
        lambda: decide(
            record(RecordedLot(BTC, "buy", D("1E+300")), RecordedLot(BTC, "buy", D(1))), account()
        ),
    ],
)
def test_an_input_that_cannot_be_judged_raises(build):
    with pytest.raises(TakeoverInputError):
        build()


def test_the_three_positions_must_agree_after_the_start():
    def check(engine, held, venue="0.010"):
        return [
            (finding.code, finding.subject)
            for finding in check_after_start((BTC,), engine=engine, venue=account(venue), held=held)
        ]

    same = {BTC: D("0.01")}
    assert check(same, same) == []
    assert check({BTC: D(0)}, {BTC: D(0)}, "0") == []
    wrong = [("post_start_mismatch", BTC)]
    assert check({BTC: D("0.02")}, same) == wrong
    assert check(same, {BTC: D("0.02")}) == wrong
    assert check(same, same, "0.02") == wrong
    assert check({}, same) == wrong
    assert check({}, {BTC: D(0)}, "0") == wrong
    assert check(same, {}) == wrong
    assert check({**same, "ETHUSDT": D(1)}, same) == [("post_start_mismatch", "ETHUSDT")]
