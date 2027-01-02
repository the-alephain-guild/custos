"""How far a deployment's ledger was reported, and its wallet balance followed.

Kept in the runner's state so that a restart goes on where the last run stopped. The end
of the last reported period is written with the period itself, in one transaction. The
balance moves on by itself as well, whenever somebody matched it with the account's income.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from custos.core.utc_time import render_utc


@dataclass(frozen=True, slots=True)
class WalletReading:
    """A wallet balance, true at some instant between asking for it and being answered.

    Both times are the venue's clock, the one income rows are stamped with.
    """

    balance: Decimal
    asked_ms: int
    answered_ms: int
    # The latest income rows known to be in this balance, by kind and id. A row that is
    # posted later with an earlier time than the reading is not among them.
    counted: frozenset[tuple[str, int]] = frozenset()

    def __post_init__(self) -> None:
        if not 0 <= self.asked_ms <= self.answered_ms or not self.balance.is_finite():
            raise ValueError("wallet reading is malformed")
        # Twenty digits before the point and eighteen after hold any balance, and let it be
        # added to the most income a read can return without rounding.
        exponent = self.balance.as_tuple().exponent
        assert isinstance(exponent, int)
        if exponent < -18 or self.balance.copy_abs() >= Decimal(10) ** 20:
            raise ValueError("wallet reading is outside its exact range")


@dataclass(frozen=True, slots=True)
class BalanceTrail:
    """How far back the balance has been followed without a gap, and where it stands.

    Every change of the balance from ``since_ms`` to ``readings`` was matched by income
    rows. A trail starts at a reading with nothing before it and says nothing about
    earlier rows, so a period that began before the trail did cannot lean on it.
    """

    since_ms: int
    readings: Mapping[str, WalletReading]

    @classmethod
    def starting_at(cls, readings: Mapping[str, WalletReading]) -> BalanceTrail:
        return cls(max(reading.answered_ms for reading in readings.values()), dict(readings))

    def read_from_ms(self, late_ms: int) -> int:
        """How early to read income from, to find rows posted up to ``late_ms`` late."""
        return max(0, min(reading.asked_ms for reading in self.readings.values()) - late_ms)


@dataclass(frozen=True, slots=True)
class WalletTrail:
    """A trail and the account it follows. Another account's balance continues nothing."""

    account: str
    trail: BalanceTrail

    def __post_init__(self) -> None:
        if not self.account.strip() or not self.trail.readings:
            raise ValueError("a wallet trail names no account or no balance")


def load_reported_through(
    connection: sqlite3.Connection, instance: UUID, generation: int
) -> datetime | None:
    """The end of the last period this generation reported. Another one starts its own."""
    row = connection.execute(
        "SELECT reported_through FROM runner_ledger_period "
        "WHERE deployment_instance_id=? AND generation=?",
        (str(instance), generation),
    ).fetchone()
    return None if row is None else datetime.fromisoformat(row[0].replace("Z", "+00:00"))


def record_reported_through(
    connection: sqlite3.Connection, instance: UUID, generation: int, through: datetime
) -> None:
    connection.execute(
        "INSERT INTO runner_ledger_period VALUES (?,?,?,?) "
        "ON CONFLICT(deployment_instance_id) DO UPDATE SET generation=excluded.generation, "
        "reported_through=excluded.reported_through, recorded_at_ns=excluded.recorded_at_ns "
        "WHERE excluded.generation>=runner_ledger_period.generation",
        (str(instance), generation, render_utc(through), time.time_ns()),
    )

    # This runs in the same transaction that records the signed period.
    # A later observation may already be waiting for the next one.
    connection.execute(
        "DELETE FROM runner_ledger_close_request WHERE deployment_instance_id=? "
        "AND (generation<? OR (generation=? AND through_second<=?))",
        (str(instance), generation, generation, int(through.timestamp())),
    )


def pending_wallet_closes(
    connection: sqlite3.Connection, instance: UUID, generation: int
) -> list[datetime]:
    return [
        datetime.fromtimestamp(row[0], UTC)
        for row in connection.execute(
            "SELECT through_second FROM runner_ledger_close_request "
            "WHERE deployment_instance_id=? AND generation=? ORDER BY through_second",
            (str(instance), generation),
        )
    ]


def request_wallet_close(
    connection: sqlite3.Connection, instance: UUID, generation: int, through: datetime
) -> None:
    """The wallet read and the period commit can finish in either order."""
    previous = connection.execute(
        "SELECT generation,reported_through FROM runner_ledger_period "
        "WHERE deployment_instance_id=?",
        (str(instance),),
    ).fetchone()
    if previous and (
        previous[0] > generation
        or (previous[0] == generation and datetime.fromisoformat(previous[1]) >= through)
    ):
        return
    connection.execute(
        "INSERT INTO runner_ledger_close_request VALUES (?,?,?) ON CONFLICT DO NOTHING",
        (str(instance), generation, int(through.timestamp())),
    )


def load_wallet_trail(
    connection: sqlite3.Connection, instance: UUID, account: str
) -> WalletTrail | None:
    rows = connection.execute(
        "SELECT account, since_ms, currency, balance, asked_ms, answered_ms, counted "
        "FROM runner_wallet_balance WHERE deployment_instance_id=? ORDER BY currency",
        (str(instance),),
    ).fetchall()
    if not rows or any(row[0] != account for row in rows):
        return None
    return WalletTrail(
        account,
        BalanceTrail(
            max(row[1] for row in rows),
            {
                row[2]: WalletReading(
                    Decimal(row[3]),
                    row[4],
                    row[5],
                    frozenset((kind, number) for kind, number in json.loads(row[6])),
                )
                for row in rows
            },
        ),
    )


def advance_wallet_trail(
    connection: sqlite3.Connection, instance: UUID, wallet: WalletTrail
) -> bool:
    """Keep ``wallet`` unless what is kept is already newer. Says whether it was kept.

    Two callers follow one balance: the period close, and the watch between closes. The one
    that read earlier must not move the other's reading back.
    """
    stored = load_wallet_trail(connection, instance, wallet.account)
    new = wallet.trail.readings
    if (
        stored is not None
        and stored.trail.readings.keys() == new.keys()
        and any(new[name].asked_ms <= kept.asked_ms for name, kept in stored.trail.readings.items())
    ):
        return False
    connection.execute(
        "DELETE FROM runner_wallet_balance WHERE deployment_instance_id=?", (str(instance),)
    )
    connection.executemany(
        "INSERT INTO runner_wallet_balance VALUES (?,?,?,?,?,?,?,?,?)",
        [
            (
                str(instance),
                name,
                wallet.account,
                wallet.trail.since_ms,
                format(reading.balance, "f"),
                reading.asked_ms,
                reading.answered_ms,
                json.dumps(sorted(reading.counted)),
                time.time_ns(),
            )
            for name, reading in sorted(new.items())
        ],
    )
    return True
