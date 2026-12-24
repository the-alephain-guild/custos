"""What a running deployment does about an order it cannot account for.

Three things leave an order's state open while the strategy goes on trading:

- the venue refused a cancel the strategy sent, so the order still rests;
- the venue has not answered an order at all;
- the engine stopped waiting for an answer and wrote down the likeliest one. Its
  in-flight check rejects an order that stayed unanswered through every query, and
  marks a cancel that stayed unanswered as done. Neither came from the venue, and a
  rejected order that turns out to rest or fill there no longer has an owner here.

For the first, the cancel is asked for again under the same discipline containment uses.
For all three, new exposure is held while the question is open: an entry on top of an
order that may still fill is the same position twice. Orders that only reduce exposure
are never held, and an order that could only reduce is not watched.

What cannot be answered from here is reported and stays held until it can be. Nothing in
this module imports NautilusTrader.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final, Literal
from uuid import UUID

from custos.core.log import get_logger
from custos.engines.nautilus.cancel_discipline import CancelDiscipline

__all__ = ["OrderIssue", "OrderWatch", "VenueOrderStanding"]

_log = get_logger("custos.nautilus_host.order_watch")

# What the engine's in-flight check writes as the reason of a rejection it made itself.
ENGINE_GAVE_UP_REASON: Final = "INFLIGHT_TIMEOUT"
# The engine gives an order up after about 25 seconds. One still unanswered past this has
# no such check running for it.
UNANSWERED_AFTER_SECS: Final = 30.0
# How soon the venue is asked again about an order it did not have or could not say.
LOOKUP_GAP_SECS: Final = 10.0
# How often it is asked about an order it does have, until that order is over.
LOOKUP_RESTING_GAP_SECS: Final = 30.0
# A request the venue already took in may take effect just after it said there was none.
LOOKUPS_BEFORE_ABSENT: Final = 2
# How long the venue may take to say before the open question is reported.
REPORT_AFTER_SECS: Final = 30.0

CANCEL_REFUSED: Final = "cancel_refused"
UNANSWERED: Final = "unanswered"
UNCONFIRMED: Final = "unconfirmed"
STILL_AT_VENUE: Final = "still_at_venue"
FILL_NOT_BOOKED: Final = "fill_not_booked"
UNOWNED_AT_START: Final = "unowned_at_start"
UNFOLLOWED_FILL: Final = "unfollowed_fill"

# What the alert tells whoever reads it to do.
ACTIONS: Final = {
    CANCEL_REFUSED: "cancel the order at the venue; the hold ends by itself",
    UNANSWERED: "check the connection and look for the order at the venue",
    UNCONFIRMED: "look for the order at the venue, then restart the runner",
    STILL_AT_VENUE: "cancel the order at the venue; the hold ends by itself",
    FILL_NOT_BOOKED: "check the position and its stop at the venue, then restart the runner",
    UNOWNED_AT_START: "cancel the order at the venue or let it fill; the hold ends by itself",
    UNFOLLOWED_FILL: "check the size of the position at the venue; the strategy protects all of it",
}


def _is_uuid(order_id: str) -> bool:
    """The only form of id a venue can be asked about; an older configuration used another."""
    try:
        UUID(order_id)
    except ValueError:
        return False
    return True


@dataclass(frozen=True, slots=True)
class VenueOrderStanding:
    """What the venue itself says about one order."""

    state: Literal["absent", "resting", "over"]
    filled_quantity: Decimal = Decimal("0")


@dataclass(frozen=True, slots=True)
class OrderIssue:
    client_order_id: str
    instrument_id: str
    reason: str
    # What waits for its answer: all of the deployment's new exposure, that on its own
    # instrument (the strategy sees to it), or none.
    holds: Literal["all", "instrument", "none"] = "all"

    @property
    def new_exposure(self) -> str:
        return {"all": "held", "instrument": "held_on_instrument", "none": "open"}[self.holds]

    @property
    def action(self) -> str:
        return ACTIONS[self.reason]


@dataclass(slots=True)
class _Guess:
    """An outcome the engine assumed."""

    instrument_id: str
    since: float
    next_lookup_at: float
    absent: int = 0


class OrderWatch:
    """One deployment's open questions about its orders, for as long as its node lives."""

    def __init__(
        self,
        *,
        deployment_instance_id: str,
        discipline: CancelDiscipline,
        clock: Callable[[], float],
        cached_order: Callable[[str], Any],
        adds_exposure: Callable[[Any], bool],
        hold: Callable[[bool], None],
        report: Callable[[OrderIssue], None],
        lookup: Callable[[str, str], Awaitable[VenueOrderStanding]] | None,
    ) -> None:
        self._deployment_instance_id = deployment_instance_id
        self._discipline = discipline
        self._clock = clock
        self._cached_order = cached_order
        self._adds_exposure = adds_exposure
        self._hold = hold
        self._report = report
        self._lookup = lookup
        self._refused: set[str] = set()
        self._cancel_sent: set[str] = set()
        self._guesses: dict[str, _Guess] = {}
        self._unanswered_since: dict[str, float] = {}
        self._issues: dict[str, OrderIssue] = {}
        self._holding = False

    @property
    def issues(self) -> tuple[OrderIssue, ...]:
        """The questions that are open long enough to need somebody's attention."""
        return tuple(self._issues.values())

    @property
    def holding(self) -> bool:
        return self._holding

    def on_order_event(self, event: Any) -> None:
        """The order sink. Never raises: a failure here must not degrade the deployment."""
        try:
            self._observe(event)
        except Exception as exc:  # noqa: BLE001 - reported here; the forwarder must not see it
            _log.error(
                "order_watch_event_failed",
                deployment_instance_id=self._deployment_instance_id,
                event_type=type(event).__name__,
                error_type=type(exc).__name__,
            )

    def _observe(self, event: Any) -> None:
        name = type(event).__name__
        # The strategy may enter on its next bar, before the next tick here.
        self._settle_if_unowned_and_over(str(getattr(event, "client_order_id", "")))
        if name not in {
            "OrderCanceled",
            "OrderCancelRejected",
            "OrderPendingCancel",
            "OrderRejected",
        }:
            return
        order_id = str(event.client_order_id)
        if name == "OrderPendingCancel":
            self._cancel_sent.add(order_id)
            return
        cancel_sent = order_id in self._cancel_sent
        self._cancel_sent.discard(order_id)
        if name == "OrderCancelRejected":
            self._refused.add(order_id)
            return
        if name == "OrderRejected":
            guessed = str(event.reason) == ENGINE_GAVE_UP_REASON
        else:
            # The venue's own word on a cancel can arrive through reconciliation too. The
            # two look alike, so where the venue can be asked, it is asked about both;
            # where it cannot, holding on every one of them would hold on good answers.
            guessed = (
                cancel_sent
                and bool(getattr(event, "reconciliation", False))
                and self._lookup is not None
            )
        if not guessed:
            return
        order = self._cached_order(order_id)
        if order is not None and not self._adds_exposure(order):
            return
        now = self._clock()
        instrument_id = str(event.instrument_id)
        self._guesses[order_id] = _Guess(instrument_id, since=now, next_lookup_at=now)
        _log.warning(
            "nt_order_outcome_unconfirmed",
            deployment_instance_id=self._deployment_instance_id,
            client_order_id=order_id,
            instrument_id=instrument_id,
            assumed="rejected" if name == "OrderRejected" else "canceled",
        )
        if self._lookup is None:
            self._raise(order_id, instrument_id, UNCONFIRMED)
        self._apply_hold()

    def unowned_at_start(self, orders: Iterable[Any]) -> None:
        """Entry orders the strategy found resting and does not follow. The strategy keeps
        its entries on that instrument back itself; other instruments go on."""
        for order in orders:
            self._raise(
                str(order.client_order_id),
                str(order.instrument_id),
                UNOWNED_AT_START,
                holds="instrument",
            )

    def unfollowed_fill(self, order_id: str, instrument_id: str) -> None:
        """An order the strategy does not follow added to its position. Said once, and
        nothing waits for it: the strategy protects the position already."""
        self._announce(OrderIssue(order_id, instrument_id, UNFOLLOWED_FILL, holds="none"))

    async def tick(self, canceler: Any, inflight: Iterable[Any]) -> None:
        """Ask again for what was refused, and settle what has been answered since."""
        self._retry_refused(canceler)
        self._watch_unanswered(inflight)
        self._settle_unowned()
        await self._look_up_guesses()
        self._apply_hold()

    def _retry_refused(self, canceler: Any) -> None:
        for order_id in tuple(self._refused):
            order = self._cached_order(order_id)
            if order is None or bool(order.is_closed) or not self._adds_exposure(order):
                self._refused.discard(order_id)
                self._settle(order_id, CANCEL_REFUSED)
                continue
            if canceler is not None:
                self._discipline.cancel(canceler, order)
            if canceler is None or self._discipline.gave_up(order_id):
                self._raise(order_id, str(order.instrument_id), CANCEL_REFUSED)

    def _watch_unanswered(self, inflight: Iterable[Any]) -> None:
        now = self._clock()
        waiting = {str(order.client_order_id): order for order in inflight}
        for order_id in tuple(self._unanswered_since):
            if order_id not in waiting:
                del self._unanswered_since[order_id]
                self._settle(order_id, UNANSWERED)
        for order_id, order in waiting.items():
            since = self._unanswered_since.setdefault(order_id, now)
            if now - since >= UNANSWERED_AFTER_SECS and self._adds_exposure(order):
                self._raise(order_id, str(order.instrument_id), UNANSWERED)

    def _settle_unowned(self) -> None:
        for order_id in tuple(self._issues):
            self._settle_if_unowned_and_over(order_id)

    def _settle_if_unowned_and_over(self, order_id: str) -> None:
        """The strategy enters again once the engine has the order closed. It may have filled
        without the engine knowing, so where the venue can be asked, all new exposure waits
        until it has said how much of the order filled."""
        issue = self._issues.get(order_id)
        if issue is None or issue.reason != UNOWNED_AT_START:
            return
        order = self._cached_order(order_id)
        if order is not None and not bool(order.is_closed):
            return
        self._settle(order_id, UNOWNED_AT_START)
        if self._lookup is not None and _is_uuid(order_id):
            now = self._clock()
            self._guesses[order_id] = _Guess(issue.instrument_id, since=now, next_lookup_at=now)
            self._apply_hold()

    async def _look_up_guesses(self) -> None:
        if self._lookup is None:
            return
        for order_id, guess in tuple(self._guesses.items()):
            if self._clock() < guess.next_lookup_at:
                continue
            try:
                standing = await self._lookup(guess.instrument_id, order_id)
            except Exception as exc:  # noqa: BLE001 - no answer is not an answer
                _log.warning(
                    "nt_order_lookup_failed",
                    deployment_instance_id=self._deployment_instance_id,
                    client_order_id=order_id,
                    error_type=type(exc).__name__,
                )
                standing = None
            now = self._clock()
            guess.next_lookup_at = now + LOOKUP_GAP_SECS
            if standing is None:
                guess.absent = 0
                if now - guess.since >= REPORT_AFTER_SECS:
                    self._raise(order_id, guess.instrument_id, UNCONFIRMED)
            elif standing.state == "absent":
                guess.absent += 1
                if guess.absent >= LOOKUPS_BEFORE_ABSENT:
                    self._forget_guess(order_id)
            elif standing.state == "resting":
                guess.absent = 0
                guess.next_lookup_at = now + LOOKUP_RESTING_GAP_SECS
                self._raise(order_id, guess.instrument_id, STILL_AT_VENUE)
            elif standing.filled_quantity <= self._booked_quantity(order_id):
                self._forget_guess(order_id)
            else:
                # The venue filled more of it than the engine knows of, and an order the
                # engine closed takes no more fills. Only a restart reads the position anew.
                guess.next_lookup_at = now + LOOKUP_RESTING_GAP_SECS
                self._raise(order_id, guess.instrument_id, FILL_NOT_BOOKED)

    def _booked_quantity(self, order_id: str) -> Decimal:
        order = self._cached_order(order_id)
        return Decimal("0") if order is None else Decimal(str(order.filled_qty))

    def _forget_guess(self, order_id: str) -> None:
        del self._guesses[order_id]
        for reason in (UNCONFIRMED, STILL_AT_VENUE, FILL_NOT_BOOKED):
            self._settle(order_id, reason)
        _log.info(
            "nt_order_outcome_confirmed",
            deployment_instance_id=self._deployment_instance_id,
            client_order_id=order_id,
        )

    def _raise(
        self,
        order_id: str,
        instrument_id: str,
        reason: str,
        holds: Literal["all", "instrument"] = "all",
    ) -> None:
        known = self._issues.get(order_id)
        if known is not None and known.reason == reason:
            return
        issue = OrderIssue(order_id, instrument_id, reason, holds)
        self._issues[order_id] = issue
        self._announce(issue)

    def _announce(self, issue: OrderIssue) -> None:
        _log.error(
            "nt_order_needs_attention",
            deployment_instance_id=self._deployment_instance_id,
            client_order_id=issue.client_order_id,
            instrument_id=issue.instrument_id,
            reason=issue.reason,
            new_exposure=issue.new_exposure,
            action=issue.action,
        )
        self._report(issue)

    def _settle(self, order_id: str, reason: str) -> None:
        issue = self._issues.get(order_id)
        if issue is None or issue.reason != reason:
            return
        del self._issues[order_id]
        _log.warning(
            "nt_order_attention_cleared",
            deployment_instance_id=self._deployment_instance_id,
            client_order_id=order_id,
            reason=reason,
        )

    def _apply_hold(self) -> None:
        held = bool(self._guesses) or any(i.holds == "all" for i in self._issues.values())
        if held == self._holding:
            return
        self._holding = held
        self._hold(held)
        _log.warning(
            "nt_new_exposure_held" if held else "nt_new_exposure_released",
            deployment_instance_id=self._deployment_instance_id,
        )
