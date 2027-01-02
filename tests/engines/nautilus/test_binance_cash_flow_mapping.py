"""Which transfer an income row was, by number alone, and what stays unexplained."""

from __future__ import annotations

from dataclasses import replace

import pytest

from custos.core.runner_fact import _cash_flow
from custos.engines.nautilus.binance_cash_flow_mapping import (
    OWN_WALLET_TYPES,
    map_transfers,
    own_wallet_record,
    sub_account_record,
)
from custos.engines.nautilus.binance_income_window import Shortfall, income_rows
from custos.engines.nautilus.ledger_http import VenueLedgerError

DAY = 86_400_000
START, END = 20_000 * DAY, 20_001 * DAY
AT = START + 5_000
SUB = "first-live"


def transfer(number=7, amount="10", time=AT, asset="USDT"):
    return {
        "symbol": "",
        "incomeType": "TRANSFER",
        "income": amount,
        "asset": asset,
        "info": "TRANSFER",
        "time": time,
        "tranId": number,
        "tradeId": "",
    }


def own(kind="MAIN_UMFUTURE", **changes):
    return {
        "asset": "USDT",
        "amount": "10",
        "type": kind,
        "status": "CONFIRMED",
        "tranId": 7,
        "timestamp": AT - 40,
        **changes,
    }


def sub(direction=1, **changes):
    ours, other = "USDT_FUTURE", "SPOT"
    return {
        "counterParty": "master",
        "email": "someone@example.com",
        "type": direction,
        "asset": "USDT",
        "qty": "10",
        "fromAccountType": other if direction == 1 else ours,
        "toAccountType": ours if direction == 1 else other,
        "status": "SUCCESS",
        "tranId": 7,
        "time": AT - 40,
        **changes,
    }


def mapped(incomes, records, **changes):
    values = {
        "window_ms": (START, END),
        "trading_mode": "live",
        "account_uid": 42,
        "sub_account": SUB,
        **changes,
    }
    return map_transfers(income_rows(incomes), [r for r in records if r is not None], **values)


# ---- what is carried -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("amount", "record", "kind", "source", "target"),
    [
        (
            "10",
            own_wallet_record(own()),
            "internal_transfer",
            ("spot", SUB),
            ("usdm_futures", SUB),
        ),
        (
            "-10",
            own_wallet_record(own("UMFUTURE_MAIN")),
            "internal_transfer",
            ("usdm_futures", SUB),
            ("spot", SUB),
        ),
        (
            "10",
            sub_account_record(sub(1)),
            "sub_account_transfer",
            ("spot", None),
            ("usdm_futures", SUB),
        ),
        (
            "-10",
            sub_account_record(sub(2)),
            "sub_account_transfer",
            ("usdm_futures", SUB),
            ("spot", None),
        ),
        (
            "-10.00",
            sub_account_record(sub(2, toAccountType="USDT_FUTURE")),
            "sub_account_transfer",
            ("usdm_futures", SUB),
            ("usdm_futures", None),
        ),
    ],
)
def test_a_transfer_is_carried_with_its_two_ends(amount, record, kind, source, target) -> None:
    found = mapped([transfer(amount=amount)], [record])

    assert (found.mapped, found.shortfalls, found.left_over) == ({("TRANSFER", 7)}, set(), ())
    (flow,) = found.cash_flows
    assert flow["kind"] == kind
    assert (flow["from"]["wallet_type"], flow["from"]["sub_account"]) == source
    assert (flow["to"]["wallet_type"], flow["to"]["sub_account"]) == target
    assert flow["cash_flow_id"] == "binance:live:42:usdm_futures:TRANSFER:7"
    assert (flow["currency"], flow["amount"], flow["fee"]) == ("USDT", "10", "0")
    # The time is the income row's: it decides which period the money belongs to.
    assert flow["occurred_at"] == "2024-10-04T00:00:05Z"
    # The wire takes the flow as it stands, and the flow cannot be edited on its way there.
    plain = {**flow, "from": dict(flow["from"]), "to": dict(flow["to"])}
    assert _cash_flow(plain) == plain
    with pytest.raises(TypeError):
        flow["from"]["sub_account"] = "x"


def test_no_address_of_a_person_is_kept() -> None:
    record = sub_account_record(sub())
    found = mapped([transfer()], [record])
    assert "example.com" not in repr(record) + repr(found)


def test_the_same_record_read_twice_is_one() -> None:
    assert mapped([transfer()], [own_wallet_record(own()), own_wallet_record(own())]).mapped


# ---- what is not ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("record", "why", "shortfall"),
    [
        (None, "no_transfer_record", Shortfall.TRANSFER_UNMATCHED),
        # Same amount and time under another number is not a match.
        (own_wallet_record(own(tranId=8)), "no_transfer_record", Shortfall.TRANSFER_UNMATCHED),
        (
            own_wallet_record(own(status="FAILED")),
            "no_transfer_record",
            Shortfall.TRANSFER_UNMATCHED,
        ),
        (own_wallet_record(own(status="PENDING")), "still_pending", Shortfall.TRANSFER_PENDING),
        (sub_account_record(sub(status="PROCESS")), "still_pending", Shortfall.TRANSFER_PENDING),
        *(
            (record, "record_contradicts_income", Shortfall.TRANSFER_UNEXPLAINED)
            for record in (
                own_wallet_record(own(amount="10.00000001")),
                own_wallet_record(own(asset="USDC")),
                own_wallet_record(own("UMFUTURE_MAIN")),
                sub_account_record(sub(2)),
            )
        ),
        (
            sub_account_record(sub(counterParty="another-sub")),
            "counterparty_not_the_master",
            Shortfall.TRANSFER_UNEXPLAINED,
        ),
        (
            sub_account_record(sub(fromAccountType="COIN_FUTURE")),
            "other_wallet_not_carried",
            Shortfall.TRANSFER_UNEXPLAINED,
        ),
        *(
            (
                own_wallet_record(own(kind)),
                "other_wallet_not_carried",
                Shortfall.TRANSFER_UNEXPLAINED,
            )
            for kind in ("FUNDING_UMFUTURE", "MARGIN_UMFUTURE", "OPTION_UMFUTURE")
        ),
    ],
)
def test_a_row_that_is_not_shown_stays_unexplained(record, why, shortfall) -> None:
    found = mapped([transfer()], [record])
    assert found.cash_flows == ()
    assert found.mapped == set()
    assert (why, 7) in found.left_over
    assert shortfall in found.shortfalls


def test_two_different_records_under_one_number_are_not_chosen_between() -> None:
    found = mapped([transfer()], [own_wallet_record(own()), sub_account_record(sub())])
    assert found.left_over == (("several_transfer_records", 7),)
    assert found.shortfalls == {Shortfall.TRANSFER_UNEXPLAINED}


def test_a_currency_the_wire_does_not_take_is_left_over() -> None:
    found = mapped([transfer(asset="BNB")], [own_wallet_record(own(asset="BNB"))])
    assert found.left_over == (("wire_cannot_carry_it", 7),)
    assert found.shortfalls == {Shortfall.TRANSFER_UNEXPLAINED}


def test_a_transfer_the_income_does_not_show_is_a_shortfall_too() -> None:
    late = mapped([], [own_wallet_record(own())])
    assert late.left_over == (("no_income_row", 7),)
    assert late.shortfalls == {Shortfall.TRANSFER_UNMATCHED}
    waiting = mapped([], [own_wallet_record(own(status="PENDING"))])
    assert waiting.shortfalls == {Shortfall.TRANSFER_PENDING}
    assert mapped([], [own_wallet_record(own(status="FAILED"))]).shortfalls == set()


def test_one_unexplained_transfer_does_not_take_the_others_with_it() -> None:
    found = mapped(
        [transfer(9, "1", AT + 1), transfer(), transfer(8, "2", AT + 2)],
        [own_wallet_record(own()), own_wallet_record(own(tranId=8, amount="2"))],
    )
    assert [flow["amount"] for flow in found.cash_flows] == ["10", "2"]
    assert found.left_over == (("no_transfer_record", 9),)


# ---- the window ----------------------------------------------------------------------


def test_a_transfer_belongs_to_the_window_its_income_row_is_in() -> None:
    """The two histories stamp it on either side of the edge; exactly one window has it."""
    for income_at, record_at in [(START, START - 40), (START - 1, START + 40)]:
        incomes = [transfer(time=income_at)]
        records = [own_wallet_record(own(timestamp=record_at))]
        before = mapped(incomes, records, window_ms=(START - DAY, START))
        after = mapped(incomes, records)
        assert not before.shortfalls and not after.shortfalls
        assert len(before.cash_flows) + len(after.cash_flows) == 1
        assert bool(after.cash_flows) == (income_at >= START)


def test_records_of_other_windows_are_not_missed_here() -> None:
    for at in (START - 1, END):
        assert mapped([], [own_wallet_record(own(timestamp=at))]).shortfalls == set()
    for at in (START, END - 1):
        assert mapped([], [own_wallet_record(own(timestamp=at))]).shortfalls


def test_other_income_is_not_looked_at() -> None:
    funding = {**transfer(), "incomeType": "FUNDING_FEE", "symbol": "BTCUSDT"}
    found = mapped([funding, transfer(8, "0")], [])
    assert (found.cash_flows, found.shortfalls) == ((), set())


# ---- records -------------------------------------------------------------------------


def test_every_own_wallet_type_that_is_asked_for_can_be_read() -> None:
    for kind in OWN_WALLET_TYPES:
        record = own_wallet_record(own(kind))
        assert record is not None
        assert record.incoming is kind.endswith("_UMFUTURE")
        assert (record.other_wallet == "spot") is ("MAIN" in kind)


@pytest.mark.parametrize(
    ("read", "row"),
    [
        (own_wallet_record, own("MAIN_MARGIN")),
        (own_wallet_record, own(status="DONE")),
        (own_wallet_record, own(status=None)),
        (own_wallet_record, own(amount="0")),
        (own_wallet_record, own(amount="-1")),
        (own_wallet_record, own(tranId=None)),
        (own_wallet_record, own(timestamp="soon")),
        (sub_account_record, sub(type=3)),
        (sub_account_record, sub(type=None)),
        (sub_account_record, sub(status="CONFIRMED")),
        (sub_account_record, sub(counterParty="")),
        (sub_account_record, sub(counterParty=None)),
        (sub_account_record, sub(fromAccountType=None)),
        (sub_account_record, sub(qty=10.0)),
        # A malformed failure is still malformed.
        (own_wallet_record, own(status="FAILED", amount="x")),
    ],
)
def test_a_malformed_record_is_refused(read, row) -> None:
    with pytest.raises(VenueLedgerError):
        read(row)


def test_a_sub_account_transfer_that_missed_the_futures_wallet_is_not_ours() -> None:
    assert sub_account_record(sub(1, toAccountType="SPOT")) is None
    assert sub_account_record(sub(2, fromAccountType="COIN_FUTURE")) is None
    assert sub_account_record(sub(status="FAILURE")) is None


def test_an_account_must_be_named() -> None:
    for changes in (
        {"trading_mode": "sandbox"},
        {"account_uid": 0},
        {"sub_account": ""},
        {"window_ms": (END, START)},
    ):
        with pytest.raises(VenueLedgerError):
            mapped([], [], **changes)
    record = own_wallet_record(own())
    assert record is not None
    with pytest.raises(VenueLedgerError):
        mapped([transfer(time=10**19)], [record], window_ms=(1, 10**20))
    assert replace(record, tran_id=8) != record
