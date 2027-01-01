"""Whether a wallet balance is explained by the account's income, said when it is not.

A balance that does not match may only be waiting for a row the venue posts late, so it is
said to a person after five minutes, once, and once more when it matches again. A row that
is not explained is said once by itself: nothing later in the wallet explains it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal
from uuid import uuid4

from custos.core.ledger_progress import WalletTrail
from custos.core.log import get_logger
from custos.core.utc_time import render_utc_nanos

_log = get_logger("custos.wallet-watch")

COMPONENT = "custos.cash_ledger"
BALANCE_DIFFERS = "balance_differs_from_income"
WAIT_SECS = 300
_MAX_ROWS = 20


@dataclass(frozen=True, slots=True)
class UnexplainedRow:
    reason: str
    kind: str
    number: int
    currency: str


@dataclass(frozen=True, slots=True)
class LateRow:
    row: UnexplainedRow
    occurred_ms: int
    # Money moved into or out of the wallet, not a result of trading.
    transfer: bool


class WalletReadRefused(RuntimeError):
    """A known refusal that operators should see before the next retry."""

    def __init__(self, reason: Literal["credential_refused", "venue_refused"]) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class WalletObservation:
    # Where the balance stands now; unchanged while it is not matched.
    wallet: WalletTrail
    # By currency, what the balance did beyond what the income explains. Empty when matched.
    differences: Mapping[str, Decimal]
    # Rows since the last match that no report can carry, or whose meaning is unknown.
    unexplained: tuple[UnexplainedRow, ...] = ()
    # Rows posted some time after their own time, since the last match.
    late: tuple[LateRow, ...] = ()
    # Money moved into or out of the wallet, and the balance explains it.
    transferred: bool = False
    # A mismatch retains the last matched trail, even though a new read succeeded.
    read_at_ms: int | None = None

    @property
    def matched(self) -> bool:
        return not self.differences


@dataclass(slots=True)
class _Standing:
    hold_id: str
    since: float
    since_ns: int
    # Already so when this run first looked.
    at_start: bool
    difference: str = ""
    reported: bool = False


class WalletReports:
    """What one run has said of its wallet. ``sign`` raises where it could not keep a report."""

    def __init__(
        self,
        sign: Callable[..., None],
        *,
        clock: Callable[[], float],
        now_ns: Callable[[], int],
    ) -> None:
        self._sign = sign
        self._clock = clock
        self._now_ns = now_ns
        self._standing: dict[str, _Standing] = {}
        self._said: set[tuple[str, int]] = set()
        self._waiting: dict[tuple[str, int], float] = {}
        self._first = True
        self._read_since = clock()
        self._last_stamp: int | None = None
        self._unread: _Standing | None = None
        self._read_reason = "not_read_yet"
        self._missing_said = False

    def observe_read(self, read_at_ms: int | None, reason: str | None) -> None:
        """A readable account and a matching balance are separate observations."""
        if reason == "account_not_named":
            if not self._missing_said:
                self._say("wallet_not_followed", level="WARN", reason=reason)
                self._missing_said = True
            return

        now = self._clock()
        stamp = self._now_ns()
        fresh = (
            reason is None
            and type(read_at_ms) is int
            and 0 <= stamp // 1_000_000 - read_at_ms < WAIT_SECS * 1000
            and (self._last_stamp is None or read_at_ms > self._last_stamp)
            and (self._unread is None or read_at_ms >= self._unread.since_ns // 1_000_000)
        )
        refused = reason in ("credential_refused", "venue_refused")
        if not fresh and self._unread is None and (refused or now - self._read_since >= WAIT_SECS):
            self._unread = _Standing(str(uuid4()), now, stamp, self._last_stamp is None)
            self._read_reason = reason if reason is not None else "stale_read"

        # A failed write is retried with the original id before any recovery.
        if self._unread is not None and not self._unread.reported:
            self._say(
                "wallet_unreadable",
                level="ERROR",
                hold_id=self._unread.hold_id,
                since=render_utc_nanos(self._unread.since_ns),
                reason=self._read_reason,
                at_start=self._unread.at_start,
            )
            self._unread.reported = True
        if not fresh or read_at_ms is None:
            return
        if self._unread is not None:
            self._say("wallet_readable", level="INFO", hold_id=self._unread.hold_id)
            self._unread = None
        # A late result cannot buy another five minutes of apparent freshness.
        self._read_since = now - (stamp // 1_000_000 - read_at_ms) / 1000
        self._last_stamp = read_at_ms

    def observe(self, seen: WalletObservation) -> None:
        for currency, difference in sorted(seen.differences.items()):
            standing = self._standing.get(currency)
            if standing is None:
                standing = _Standing(str(uuid4()), self._clock(), self._now_ns(), self._first)
                self._standing[currency] = standing
                _log.warning("runner_wallet_balance_differs", currency=currency)
            standing.difference = format(difference, "f")
            if not standing.reported and self._clock() - standing.since >= WAIT_SECS:
                self._say(
                    "wallet_balance_unexplained",
                    level="ERROR",
                    hold_id=standing.hold_id,
                    reason=BALANCE_DIFFERS,
                    currency=currency,
                    difference=standing.difference,
                    since=render_utc_nanos(standing.since_ns),
                    at_start=standing.at_start,
                )
                standing.reported = True
        for currency, standing in list(self._standing.items()):
            if currency in seen.differences:
                continue
            if standing.reported:
                self._say(
                    "wallet_balance_explained",
                    level="INFO",
                    hold_id=standing.hold_id,
                    reason=BALANCE_DIFFERS,
                    currency=currency,
                    difference="0",
                    since=render_utc_nanos(standing.since_ns),
                    detail=str(int(max(0.0, self._clock() - standing.since))),
                )
            del self._standing[currency]
        self._say_rows(seen.unexplained)
        self._first = False

    def observe_period(self, rows: Iterable[UnexplainedRow], *, last: bool) -> None:
        """What a period close could not account for: above all, transfers whose other side
        is not found, or not one that can be reported.

        The record may only be late, so one is said after five minutes, or at once when
        this is the ``last`` look at its period.
        """
        found = {(row.kind, row.number): row for row in rows}
        self._waiting = {key: self._waiting.get(key, self._clock()) for key in found}
        self._say_rows(
            row
            for key, row in found.items()
            if last or self._clock() - self._waiting[key] >= WAIT_SECS
        )

    def _say_rows(self, rows: Iterable[UnexplainedRow]) -> None:
        new = [row for row in rows if (row.kind, row.number) not in self._said]
        for reason in sorted({row.reason for row in new}):
            group = [row for row in new if row.reason == reason]
            self._say(
                "wallet_income_unexplained",
                level="ERROR",
                reason=reason,
                rows=len(group),
                detail=[
                    {"kind": row.kind, "id": str(row.number), "currency": row.currency}
                    for row in group[:_MAX_ROWS]
                ],
            )
            self._said |= {(row.kind, row.number) for row in group}

    def _say(self, message: str, *, level: str, **fields: Any) -> None:
        self._sign(level=level, component=COMPONENT, message=message, structured_fields=fields)
        log = {"INFO": _log.info, "WARN": _log.warning, "ERROR": _log.error}[level]
        log(f"runner_{message}", **fields)


__all__ = [
    "BALANCE_DIFFERS",
    "COMPONENT",
    "LateRow",
    "UnexplainedRow",
    "WalletObservation",
    "WalletReports",
]
