from dataclasses import replace
from datetime import timedelta

import pytest

from custos.core.order_probe_rehearsal import Observation, Outcome, VenueSnapshot, rehearse_probe
from tests.engines.nautilus.test_binance_key_restrictions import _accepted
from tests.test_order_probe_evidence import APPROVAL, EXPECTED, NOW, key

VENUE = VenueSnapshot(
    "XRPUSDT-PERP.BINANCE", EXPECTED.binance_uid, "2", "2.01", "0.01", "1", "6", "0.06", 80
)
OPEN = Observation("op1-" + EXPECTED.approval_id.replace("-", ""), "open", 10, "0", 0, "0")
ACK = replace(OPEN, state="cancel_ack", elapsed_ms=60005)
FINAL = replace(OPEN, state="canceled", elapsed_ms=61000)


def run(**changes):
    args = dict(
        approval=APPROVAL,
        control=key("control"),
        expected=EXPECTED,
        venue=VENUE,
        restrictions=_accepted(),
        at=NOW,
        price="1.9",
        quantity="6",
        observations=(OPEN, ACK, FINAL),
    )
    return rehearse_probe(**(args | changes))


def test_replay_only_with_post_cancel_readback():
    assert run() == Outcome.CLEAN
    assert run(observations=(replace(OPEN, state="unknown"), OPEN, ACK, FINAL)) == Outcome.CLEAN
    assert run(observations=(replace(OPEN, state="expired"),)) == Outcome.NOT_BOOKED


@pytest.mark.parametrize(
    "events",
    [
        (),
        (OPEN,),
        (OPEN, ACK),
        (OPEN, FINAL),
        (OPEN, ACK, replace(FINAL, filled_quantity="0.1")),
        (OPEN, ACK, replace(FINAL, trade_count=1)),
        (OPEN, ACK, replace(FINAL, position_delta="1")),
        (OPEN, ACK, replace(FINAL, elapsed_ms=90001)),
        (OPEN, ACK, replace(FINAL, client_order_id="different")),
        (OPEN, ACK, FINAL, replace(FINAL, state="unknown")),
    ],
)
def test_uncertainty_or_any_fill_needs_review(events):
    assert run(observations=events) == Outcome.REVIEW


@pytest.mark.parametrize(
    "change",
    [
        {"restrictions": _accepted() | {"enableWithdrawals": True}},
        {"restrictions": {}},
        {"at": NOW + timedelta(hours=3)},
        {"approval": APPROVAL | {"signature": "abc"}},
        {"venue": replace(VENUE, minimum_notional="11")},
        {"venue": replace(VENUE, minimum_notional="5")},
        {"venue": replace(VENUE, binance_uid="123")},
        {"venue": replace(VENUE, clock_skew_ms=30001)},
        {"venue": replace(VENUE, safe_offset_fraction="0.009")},
        {"price": "1.995"},
        {"price": "2.01"},
        {"price": "1.8"},
        {"quantity": "7"},
        {"quantity": "2"},
    ],
)
def test_rejects_unapproved_or_incompatible_proposals(change):
    assert run(**change) == Outcome.REFUSED
