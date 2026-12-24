"""Signed reports of what stands in one running deployment, once at its start and its end.

Two things a person has to hear of and nothing else says: that the runner stopped the
deployment from adding to its position, and that a position has no stop at the venue. Both
are asked for at an interval and reported when they change. A run that ends says nothing of
what still stood: its position stays as it is, and so does whatever was wrong with it.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import uuid4

from custos.core.log import get_logger
from custos.core.utc_time import render_utc_nanos

_log = get_logger("custos.standing-reports")

EXPOSURE = "custos.new_exposure"
PROTECTION = "custos.position_protection"
ACCOUNT_UNREADABLE = "account_unreadable"
_ESCALATE_AFTER_SECS = 300
# A refusal's name at the gate, where the report has another one; None: said elsewhere.
_REASONS: Mapping[str, str | None] = {
    # Before its opening is released a deployment has not started to trade.
    "opening_not_released": None,
    # The change itself is signed, with who asked for it.
    "reduce_only": None,
    "takeover_in_progress": None,
    "new_exposure_held": "order_unanswered",
}
_UNCONFIGURED = "not_configured"
_UNPROTECTED_REASONS = frozenset(
    {
        "refused_by_venue",
        "refused_by_gate",
        "unanswered",
        "withdrawn",
        "price_unavailable",
        _UNCONFIGURED,
    }
)
_CODE = re.compile(r"-?[0-9]{1,8}")
_INSTRUMENT = re.compile(r"[A-Za-z0-9._:/-]{1,64}")

Sign = Callable[..., None]


@dataclass(slots=True)
class _Standing:
    hold_id: str
    since: float
    escalated: bool = False


class StandingReports:
    """What stands in one run. ``sign`` raises where it could not keep the report."""

    def __init__(self, sign: Sign, *, clock: Callable[[], float]) -> None:
        self._sign = sign
        self._clock = clock
        self._held: dict[str, _Standing] = {}
        self._bare: dict[tuple[str, str], _Standing] = {}
        self._unconfigured: set[tuple[str, str]] = set()
        self._first = {EXPOSURE: True, PROTECTION: True}

    def observe_exposure(self, refusals: Iterable[str]) -> None:
        """What the order gate refuses new exposure for now."""
        reasons = {_REASONS.get(name, name) for name in refusals} - {None}
        for reason in sorted(reasons - self._held.keys()):
            standing = _Standing(str(uuid4()), self._clock())
            self._report_held(standing, reason, level="WARN")
            self._held[reason] = standing
        for reason, standing in list(self._held.items()):
            if reason not in reasons:
                self._report(
                    EXPOSURE,
                    "new_exposure_resumed",
                    level="INFO",
                    hold_id=standing.hold_id,
                    reason=reason,
                    detail=str(self._seconds(standing.since)),
                )
                del self._held[reason]
            elif (
                reason == ACCOUNT_UNREADABLE
                and not standing.escalated
                and self._clock() - standing.since >= _ESCALATE_AFTER_SECS
            ):
                self._report_held(standing, reason, level="ERROR")
                standing.escalated = True
        self._first[EXPOSURE] = False

    def observe_protection(self, rows: Iterable[Any]) -> None:
        """The positions the strategy says have no stop. Raises ValueError for unusable ones."""
        found = {}
        for row in rows:
            fields = _unprotected(row)
            found[(fields["instrument"], fields["side"])] = fields
        for key, fields in found.items():
            # A way of placing stops that places none is a choice, said once for a position.
            if fields["reason"] == _UNCONFIGURED:
                if key not in self._unconfigured:
                    self._report_bare(str(uuid4()), fields, level="WARN")
                    self._unconfigured.add(key)
            elif key not in self._bare:
                standing = _Standing(str(uuid4()), self._clock())
                self._report_bare(standing.hold_id, fields, level="ERROR")
                self._bare[key] = standing
        for key, standing in list(self._bare.items()):
            if key not in found:
                self._report(
                    PROTECTION,
                    "position_protected",
                    level="INFO",
                    hold_id=standing.hold_id,
                    instrument=key[0],
                    side=key[1],
                    detail=str(self._seconds(standing.since)),
                )
                del self._bare[key]
        self._unconfigured &= found.keys()
        self._first[PROTECTION] = False

    def _report_held(self, standing: _Standing, reason: str, *, level: str) -> None:
        self._report(
            EXPOSURE,
            "new_exposure_held",
            level=level,
            hold_id=standing.hold_id,
            reason=reason,
            at_start=self._first[EXPOSURE],
        )

    def _report_bare(self, hold_id: str, fields: Mapping[str, Any], *, level: str) -> None:
        self._report(
            PROTECTION,
            "position_unprotected",
            level=level,
            hold_id=hold_id,
            at_start=self._first[PROTECTION],
            **fields,
        )

    def _report(self, component: str, message: str, *, level: str, **fields: Any) -> None:
        self._sign(level=level, component=component, message=message, structured_fields=fields)
        say = {"INFO": _log.info, "WARN": _log.warning}.get(level, _log.error)
        say(f"runner_{message}", **fields)

    def _seconds(self, since: float) -> int:
        return int(max(0.0, self._clock() - since))


def _unprotected(row: Any) -> dict[str, Any]:
    """The row as it is signed. It comes from the strategy's artifact, so none of it is trusted."""
    instrument, side, reason, code = row.instrument_id, row.side, row.reason, row.code
    quantity, since, attempts = row.quantity, row.since_ns, row.attempts
    if (
        type(instrument) is not str
        or not _INSTRUMENT.fullmatch(instrument)
        or side not in {"long", "short"}
        or type(quantity) is not Decimal
        or not quantity.is_finite()
        or quantity <= 0
        or type(since) is not int
        or since < 0
        or type(attempts) is not int
        or attempts < 0
        or reason not in _UNPROTECTED_REASONS
        or not (code is None or (type(code) is str and _CODE.fullmatch(code)))
    ):
        raise ValueError("a strategy reported an unprotected position this runner cannot read")
    return {
        "instrument": instrument,
        "side": side,
        "quantity": format(quantity, "f"),
        "since": render_utc_nanos(since),
        "attempts": attempts,
        "reason": reason,
        "code": code,
    }


__all__ = ["ACCOUNT_UNREADABLE", "EXPOSURE", "PROTECTION", "StandingReports"]
