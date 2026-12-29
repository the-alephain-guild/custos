"""Replay a proposed post-only probe locally. No exchange client or live execution path.

Even a clean rehearsal produces only a local outcome. It cannot sign a probe
receipt or satisfy the deployment gate.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import localcontext
from enum import StrEnum
from typing import Any

from custos.core.order_probe_evidence import (
    ConfirmedProbe,
    ProbeKey,
    _confirmed_approval,
    _positive,
    _time,
)
from custos.engines.nautilus.binance_key_restrictions import judge_key_restrictions


class Outcome(StrEnum):
    REFUSED = "local_rejected"
    REVIEW = "manual_review"
    NOT_BOOKED = "not_booked"
    CLEAN = "rehearsal_canceled_without_fill"


@dataclass(frozen=True)
class VenueSnapshot:
    instrument: str
    binance_uid: str
    best_bid: str
    best_ask: str
    price_tick: str
    quantity_step: str
    minimum_notional: str
    safe_offset_fraction: str  # exchange protection interval after the safety margin
    clock_skew_ms: int


@dataclass(frozen=True)
class Observation:
    client_order_id: str
    state: str
    elapsed_ms: int
    filled_quantity: str
    trade_count: int
    position_delta: str


def _reconcile(client_id: str, observations: tuple[Observation, ...]) -> Outcome:
    # A timeout leads only to lookup by the same ID. A cancel acknowledgment is
    # never a final observation. A late fill invalidates the whole rehearsal.
    previous = 0
    rested = canceled = False
    for observation in observations:
        if (
            observation.client_order_id != client_id
            or type(observation.elapsed_ms) is not int
            or not previous <= observation.elapsed_ms <= 90000
            or observation.filled_quantity != "0"
            or type(observation.trade_count) is not int
            or observation.trade_count != 0
            or observation.position_delta != "0"
        ):
            return Outcome.REVIEW
        previous = observation.elapsed_ms
        if observation.state == "unknown":
            continue
        if observation.state == "open" and not canceled and previous <= 60000:
            rested = True
        elif observation.state == "cancel_ack" and rested and not canceled:
            canceled = True
        elif observation.state == "canceled" and canceled:
            continue
        elif observation.state == "expired" and not rested and observation is observations[-1]:
            return Outcome.NOT_BOOKED
        else:
            return Outcome.REVIEW
    if canceled and observations[-1].state == "canceled":
        return Outcome.CLEAN
    return Outcome.REVIEW


def allows_probe_order(
    *,
    approval: dict[str, Any],
    control: ProbeKey,
    expected: ConfirmedProbe,
    restrictions: object,
    venue: VenueSnapshot,
    price: str,
    quantity: str,
    at: datetime,
) -> bool:
    """Check an exact proposal against the signed limits and the current venue rules."""
    try:
        a = _confirmed_approval(approval, control, expected)
        if (
            venue.instrument != a["instrument_id"]
            or venue.binance_uid != expected.binance_uid
            or type(venue.clock_skew_ms) is not int
            or abs(venue.clock_skew_ms) > 30000
            or at.tzinfo is None
            or not _time(a["requested_at"]) <= _time(a["approved_at"]) <= at
            or at + timedelta(seconds=30) > _time(a["expires_at"])
            or not judge_key_restrictions(restrictions).accepted
        ):
            return False
        with localcontext() as ctx:
            ctx.prec = 90
            bid, ask = _positive(venue.best_bid), _positive(venue.best_ask)
            px, qty = _positive(price), _positive(quantity)
            minimum = _positive(venue.minimum_notional)
            tick = _positive(venue.price_tick)
            offset = min(_positive(venue.safe_offset_fraction), _positive("0.05"))
            buy = a["side"] == "buy"
            reference = bid if buy else ask
            distance = bid - px if buy else px - ask
            if (
                bid >= ask
                or px % tick
                or qty % _positive(venue.quantity_step)
                or not _positive(a["price_bounds"]["min_price"])
                <= px
                <= _positive(a["price_bounds"]["max_price"])
                or not minimum <= px * qty <= min(minimum * 2, _positive(a["max_notional"]))
                or minimum * 2 > 20
                or _positive(a["max_notional"]) > 20
                or not reference * _positive("0.01") <= distance <= reference * offset
                or reference * offset - distance >= tick
            ):
                return False
    except (ValueError, TypeError, KeyError, ArithmeticError, OverflowError):
        return False
    return True


def rehearse_probe(
    *,
    approval: dict[str, Any],
    control: ProbeKey,
    expected: ConfirmedProbe,
    restrictions: object,
    venue: VenueSnapshot,
    price: str,
    quantity: str,
    at: datetime,
    observations: tuple[Observation, ...],
) -> Outcome:
    """Validate one historical proposal and reconcile its simulated events."""
    if not allows_probe_order(
        approval=approval,
        control=control,
        expected=expected,
        restrictions=restrictions,
        venue=venue,
        price=price,
        quantity=quantity,
        at=at,
    ):
        return Outcome.REFUSED
    return _reconcile("op1-" + expected.approval_id.replace("-", ""), observations)
