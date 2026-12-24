"""What stands in a run is signed once when it starts and once when it ends."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from custos.core.standing_reports import StandingReports

PERP = "BTCUSDT-PERP.BINANCE"


class Log:
    def __init__(self) -> None:
        self.now = 1_000.0
        self.signed: list[dict[str, Any]] = []
        self.full = False
        self.reports = StandingReports(self.sign, clock=lambda: self.now)

    def sign(self, **report: Any) -> None:
        if self.full:
            raise OSError("no space")
        self.signed.append(report)

    def take(self) -> list[tuple[str, str, dict[str, Any]]]:
        taken = [
            (row["level"], row["message"], dict(row["structured_fields"])) for row in self.signed
        ]
        self.signed.clear()
        return taken


@pytest.fixture
def log() -> Log:
    return Log()


def bare(**changed: Any) -> SimpleNamespace:
    row = {
        "instrument_id": PERP,
        "side": "long",
        "quantity": Decimal("0.0300"),
        "since_ns": 1_766_550_400 * 10**9,
        "attempts": 2,
        "reason": "refused_by_venue",
        "code": "-2021",
    }
    return SimpleNamespace(**{**row, **changed})


def test_each_reason_has_its_own_start_and_end(log: Log) -> None:
    log.reports.observe_exposure(())
    log.reports.observe_exposure(("breaker_frozen", "new_exposure_held"))
    log.reports.observe_exposure(("breaker_frozen", "new_exposure_held"))
    frozen, unanswered = log.take()
    assert (frozen[0], frozen[1], unanswered[0]) == ("WARN", "new_exposure_held", "WARN")
    assert (frozen[2]["reason"], unanswered[2]["reason"]) == ("breaker_frozen", "order_unanswered")
    assert frozen[2]["at_start"] is False
    assert frozen[2]["hold_id"] != unanswered[2]["hold_id"]

    log.now += 42.9
    log.reports.observe_exposure(("breaker_frozen",))
    assert log.take() == [
        (
            "INFO",
            "new_exposure_resumed",
            {"hold_id": unanswered[2]["hold_id"], "reason": "order_unanswered", "detail": "42"},
        )
    ]
    log.reports.observe_exposure(("breaker_frozen", "new_exposure_held"))
    ((_, _, again),) = log.take()
    assert again["hold_id"] != unanswered[2]["hold_id"]


def test_what_a_run_finds_at_its_start_says_so(log: Log) -> None:
    log.reports.observe_exposure(("breaker_frozen",))
    log.reports.observe_protection([bare()])
    assert [fields["at_start"] for _, _, fields in log.take()] == [True, True]


def test_what_is_signed_elsewhere_or_is_no_finding_is_left_out(log: Log) -> None:
    log.reports.observe_exposure(("opening_not_released", "reduce_only", "takeover_in_progress"))
    assert log.take() == []


def test_an_account_unreadable_for_five_minutes_is_an_error_once(log: Log) -> None:
    log.reports.observe_exposure(("account_unreadable", "breaker_frozen"))
    first = {fields["reason"]: fields["hold_id"] for _, _, fields in log.take()}
    log.now += 299
    log.reports.observe_exposure(("account_unreadable", "breaker_frozen"))
    assert log.take() == []
    for _ in range(2):
        log.now += 1
        log.reports.observe_exposure(("account_unreadable", "breaker_frozen"))
    ((level, message, fields),) = log.take()
    assert (level, message, fields["reason"]) == (
        "ERROR",
        "new_exposure_held",
        "account_unreadable",
    )
    assert fields["hold_id"] == first["account_unreadable"]


def test_a_position_without_a_stop_is_reported_until_it_has_one(log: Log) -> None:
    log.reports.observe_protection([])
    log.reports.observe_protection([bare()])
    log.reports.observe_protection([bare(attempts=3, reason="unanswered", code=None)])
    ((level, message, fields),) = log.take()
    hold = fields.pop("hold_id")
    assert (level, message) == ("ERROR", "position_unprotected")
    assert fields == {
        "at_start": False,
        "instrument": PERP,
        "side": "long",
        "quantity": "0.0300",
        "since": "2025-12-24T04:26:40Z",
        "attempts": 2,
        "reason": "refused_by_venue",
        "code": "-2021",
    }
    log.now += 61
    # The other side of the same instrument is another position.
    log.reports.observe_protection([bare(side="short")])
    short, ended = log.take()
    assert (short[1], short[2]["side"]) == ("position_unprotected", "short")
    assert ended == (
        "INFO",
        "position_protected",
        {"hold_id": hold, "instrument": PERP, "side": "long", "detail": "61"},
    )


def test_a_position_that_has_no_stop_by_choice_is_said_once(log: Log) -> None:
    chosen = bare(reason="not_configured", code=None, attempts=0)
    log.reports.observe_protection([chosen])
    log.reports.observe_protection([chosen])
    ((level, _, fields),) = log.take()
    assert (level, fields["reason"]) == ("WARN", "not_configured")
    log.reports.observe_protection([])
    assert log.take() == []
    # The next position is another one.
    log.reports.observe_protection([chosen])
    assert len(log.take()) == 1


def test_a_report_that_was_not_kept_is_made_again(log: Log) -> None:
    log.reports.observe_exposure(())
    log.reports.observe_protection([])
    log.full = True
    for observe, seen in (
        (log.reports.observe_exposure, ("breaker_frozen",)),
        (log.reports.observe_protection, [bare()]),
    ):
        with pytest.raises(OSError):
            observe(seen)
        log.full = False
        observe(seen)
        ((_, _, held),) = log.take()
        log.full = True
        with pytest.raises(OSError):
            observe(())
        log.full = False
        observe(())
        ((_, _, ended),) = log.take()
        assert ended["hold_id"] == held["hold_id"]
        log.full = True


@pytest.mark.parametrize(
    "changed",
    [
        {"instrument_id": "BTC USDT"},
        {"instrument_id": "x" * 65},
        {"side": "both"},
        {"quantity": Decimal("0")},
        {"quantity": Decimal("NaN")},
        {"quantity": 0.03},
        {"since_ns": -1},
        {"since_ns": True},
        {"attempts": "2"},
        {"attempts": -1},
        {"reason": "the venue said: key=abc"},
        {"code": "Margin is insufficient"},
        {"code": -2021},
    ],
)
def test_a_row_the_runner_cannot_read_is_not_signed(log: Log, changed: Any) -> None:
    with pytest.raises(ValueError, match="cannot read"):
        log.reports.observe_protection([bare(), bare(**changed)])
    assert log.take() == []
