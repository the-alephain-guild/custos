"""Recover a single linear perpetual's complete cycle from signed trade observations."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, Inexact, localcontext

from custos.core.order_reservation_boundary import fill_source_id
from custos.core.runner_fact import RunnerFactContractError
from custos.core.takeover_state import TakeoverBooks


@dataclass(frozen=True, slots=True)
class ClosedCycle:
    opening_order: str
    opened_at: str
    net: Decimal


def recovered_cycle(
    fills: Sequence[Mapping[str, str]],
    books: TakeoverBooks,
    *,
    position: str,
    instrument: str,
    venue: str,
    currency: str,
    closing_order: str,
    closed_at: str,
) -> ClosedCycle:
    """Match the net at takeover, then require the closing fill to leave exactly zero.

    For a flat linear position, sell proceeds less buy cost and all commissions
    give its net result, including any partial exits before the restart.
    """
    if not fills or not books.lots or not closing_order or currency != "USDT":
        raise RunnerFactContractError("recovered close lacks a complete USDT position cycle")
    lot_side = books.lots[0].side
    if any(
        (lot.position_id, lot.instrument_id, lot.side) != (position, instrument, lot_side)
        for lot in books.lots
    ):
        raise RunnerFactContractError("recovered close differs from the position taken over")
    if fills[-1]["client_order_id"] != closing_order or fills[-1]["occurred_at"] != closed_at:
        raise RunnerFactContractError("last execution differs from the closing order or time")
    opening = fills[0]["client_order_id"]
    if not opening:
        raise RunnerFactContractError("recovered position lacks its opening order")
    with localcontext() as context:
        context.prec = 96
        context.traps[Inexact] = True
        restored = sum((lot.quantity for lot in books.lots), Decimal(0))
        net = quantity = Decimal(0)
        seen = set()
        entries: dict[str, Decimal] = {}
        before_restart = True
        previous = None
        for index, fill in enumerate(fills):
            if (
                fill["venue"] != venue
                or fill["instrument"] != instrument
                or fill["currency"] != currency
                or fill.get("fee_currency", currency) != currency
                or fill["side"] not in ("buy", "sell")
            ):
                raise RunnerFactContractError("incompatible trade in recovered position")
            at = datetime.fromisoformat(fill["occurred_at"])
            source = fill_source_id("venue", fill["venue_trade_id"])
            if source in seen or (previous is not None and at < previous):
                raise RunnerFactContractError("ambiguous trade history in recovered position")
            previous = at
            seen.add(source)
            if source not in books.booked and before_restart:
                if quantity != restored or any(
                    entries.get(lot.client_order_id, Decimal(0)) < lot.quantity
                    for lot in books.lots
                ):
                    raise RunnerFactContractError(
                        "trade history differs from the recovered quantity"
                    )
                before_restart = False
            elif source in books.booked and not before_restart:
                raise RunnerFactContractError("recovered fills are out of sequence")
            amount = Decimal(fill["quantity"])
            price = Decimal(fill["price"])
            fee = Decimal(fill["fee"])
            if not all(v.is_finite() for v in (amount, price, fee)) or min(amount, price) <= 0:
                raise RunnerFactContractError("invalid execution in recovered position")
            if before_restart and fill["side"] == lot_side:
                order = fill["client_order_id"]
                entries[order] = entries.get(order, Decimal(0)) + amount
            quantity += amount if fill["side"] == lot_side else -amount
            if quantity < 0 or (not quantity and index < len(fills) - 1):
                raise RunnerFactContractError("recovered cycle reversed or closed before this exit")
            net += amount * price * (1 if fill["side"] == "sell" else -1) - fee
        if before_restart or quantity:
            raise RunnerFactContractError("recovered cycle does not end flat after takeover")
        return ClosedCycle(opening, fills[0]["occurred_at"], net)
