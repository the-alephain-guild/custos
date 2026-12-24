"""What the runner's own books say of a deployment whose engine is not running.

Read before a released deployment is started again, to compare it with the account. The
books name instruments and positions as the engine does; nothing here knows a venue.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Literal
from uuid import UUID

if TYPE_CHECKING:
    from custos.core.runner_fact import RunnerFactOutbox

Side = Literal["buy", "sell"]
# How an order's direction is kept: an entry by the position it opens, any other by its side.
_DIRECTIONS: dict[str, tuple[Side, bool]] = {
    "long": ("buy", True),
    "short": ("sell", True),
    "buy": ("buy", False),
    "sell": ("sell", False),
}


@dataclass(frozen=True, slots=True)
class PlacedOrder:
    client_order_id: str
    side: Side
    opens: bool
    protective: bool
    # Its end was reported. It is kept for a while, because a fill may still come.
    released: bool


@dataclass(frozen=True, slots=True)
class OpenLot:
    position_id: str
    instrument_id: str
    client_order_id: str
    side: Side
    quantity: Decimal


@dataclass(frozen=True, slots=True)
class TakeoverBooks:
    orders: tuple[PlacedOrder, ...]
    lots: tuple[OpenLot, ...]
    # The position each instrument was last booked under, also once it is flat.
    positions: dict[str, str]
    # Fills already in the books, by ``fill_source_id``.
    booked: frozenset[str]
    engine_strategy_id: str | None

    def position_id(self, instrument_id: str) -> str | None:
        """The id a fill in this instrument belongs under, or None if it cannot be known."""
        known = self.positions.get(instrument_id)
        if known is None and self.engine_strategy_id is not None:
            # The engine nets every fill of one strategy in one instrument under this id.
            return f"{instrument_id}-{self.engine_strategy_id}"
        return known


def load_books(outbox: RunnerFactOutbox, instance: UUID) -> TakeoverBooks:
    from custos.core.runner_fact import RunnerStateAuthorityError

    key = str(instance)
    with outbox.scoped_connection(instance=instance) as connection:
        if not connection.in_transaction:
            connection.execute("BEGIN")  # one state of the books, not five
        orders = connection.execute(
            "SELECT identity.client_order_id, identity.direction, identity.order_role, "
            "released.released_at_ns FROM runner_order_identity AS identity "
            "LEFT JOIN runner_order_identity_release AS released "
            "USING (deployment_instance_id, client_order_id) "
            "WHERE identity.deployment_instance_id=? ORDER BY identity.remembered_at_ns, "
            "identity.client_order_id",
            (key,),
        ).fetchall()
        lots = connection.execute(
            "SELECT lot.position_id, lot.instrument_id, lot.client_order_id, lot.side, "
            "reservation.filled_quantity FROM runner_position_exposure_lot AS lot "
            "JOIN order_reservation AS reservation "
            "USING (deployment_instance_id, client_order_id) "
            "WHERE lot.deployment_instance_id=? ORDER BY lot.opened_at_ns, lot.client_order_id",
            (key,),
        ).fetchall()
        prefix = f"runner-order-reservation:{key}:"
        events = connection.execute(
            "SELECT event_id FROM runner_order_reservation_event "
            "WHERE deployment_instance_id=? AND event_kind IN "
            "('fill','position_reduction','position_reduction_fifo')",
            (key,),
        ).fetchall()
        strategy = connection.execute(
            "SELECT strategy_id FROM runner_engine_strategy WHERE deployment_instance_id=?",
            (key,),
        ).fetchone()
    placed = []
    for row in orders:
        if row["direction"] not in _DIRECTIONS:
            raise RunnerStateAuthorityError("a recorded order has an unknown direction")
        side, opens = _DIRECTIONS[row["direction"]]
        placed.append(
            PlacedOrder(
                str(row["client_order_id"]),
                side,
                opens,
                row["order_role"] == "protective_stop",
                row["released_at_ns"] is not None,
            )
        )
    booked = set()
    for row in events:
        event = str(row["event_id"])
        # <prefix><fill or fill_reduce>:<fill source, three parts>:<order or position>
        if not event.startswith(prefix):
            raise RunnerStateAuthorityError("a booked fill names another deployment")
        booked.add(":".join(event[len(prefix) :].split(":")[1:4]))
    return TakeoverBooks(
        orders=tuple(placed),
        lots=tuple(
            OpenLot(
                str(row["position_id"]),
                str(row["instrument_id"]),
                str(row["client_order_id"]),
                row["side"],
                Decimal(str(row["filled_quantity"])),
            )
            for row in lots
            if Decimal(str(row["filled_quantity"])) != 0
        ),
        positions={str(row["instrument_id"]): str(row["position_id"]) for row in lots},
        booked=frozenset(booked),
        engine_strategy_id=None if strategy is None else str(strategy["strategy_id"]),
    )


def remember_engine_strategy(outbox: RunnerFactOutbox, instance: UUID, strategy_id: str) -> None:
    if not strategy_id.strip():
        raise ValueError("the engine's strategy has no name")
    with outbox.scoped_connection(instance=instance, write=True) as connection:
        connection.execute(
            "INSERT INTO runner_engine_strategy "
            "(deployment_instance_id, strategy_id, recorded_at_ns) VALUES (?,?,?) "
            "ON CONFLICT(deployment_instance_id) DO UPDATE SET "
            "strategy_id=excluded.strategy_id, recorded_at_ns=excluded.recorded_at_ns "
            "WHERE strategy_id<>excluded.strategy_id",
            (str(instance), strategy_id, time.time_ns()),
        )


def remember_kept_risk_state(outbox: RunnerFactOutbox, instance: UUID) -> None:
    """Keep that a run of this deployment has written its strategy's risk state."""
    with outbox.scoped_connection(instance=instance, write=True) as connection:
        connection.execute(
            "UPDATE runner_engine_strategy SET keeps_risk_state=1 WHERE deployment_instance_id=?",
            (str(instance),),
        )


def risk_state_was_kept(outbox: RunnerFactOutbox, instance: UUID) -> bool:
    with outbox.scoped_connection(instance=instance) as connection:
        row = connection.execute(
            "SELECT keeps_risk_state FROM runner_engine_strategy WHERE deployment_instance_id=?",
            (str(instance),),
        ).fetchone()
    return row is not None and bool(row["keeps_risk_state"])
