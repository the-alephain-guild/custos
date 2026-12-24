"""Settle a released Binance deployment's books with its account before it starts again.

While the engine was down a stop may have filled, a person may have traded, or an order
whose answer never came may have been taken. So before the engine starts, the account is
read and compared with what this runner recorded. Fills of the deployment's own orders that
it has not booked are booked and signed, under the same identities as if their events had
arrived; a fill that also arrives as an event later is then counted once. Any other
difference is final: the engine is not started and the position stays as it is.

Nothing is written before the whole comparison agrees. A crash between two bookings is
harmless, because the next start books only what is still missing.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol

from custos.core.engine_lifecycle import LiveTakeoverRefused, LiveTakeoverUnavailable
from custos.core.log import get_logger
from custos.core.opening_inventory_contract import BINANCE_SETTLEMENT_CURRENCY
from custos.core.order_reservation_boundary import fill_source_id, reservation_event_id
from custos.core.runner_fact import (
    RunnerFactAuthority,
    RunnerPostTradeRiskBreach,
    RunnerStateAuthorityError,
)
from custos.core.runner_fact_producer import order_fill_facts
from custos.core.takeover_state import PlacedOrder, TakeoverBooks
from custos.core.utc_time import render_utc_nanos
from custos.engines.nautilus.binance_account_reader import (
    AccountReadingUnsettled,
    BinanceAccountReader,
)
from custos.engines.nautilus.binance_ledger import BinanceVenueLedgerError, venue_client_order_id
from custos.engines.nautilus.binance_rest import BinanceRefused, BinanceRestError
from custos.engines.nautilus.binance_takeover import (
    DeploymentRecord,
    OrderOutcome,
    RecordedLot,
    RecordedOrder,
    TakeoverDecision,
    TakeoverInputError,
    VenueFill,
    VenueTrade,
    decide_takeover,
)
from custos.engines.nautilus.venue_binance import BINANCE_VENUE, build_instrument_id_strings

_log = get_logger("custos.binance-position-takeover")

_VENUE_SOURCE = "venue"


class TakeoverStore(Protocol):
    async def load_takeover_books(self, deployment_instance_id: Any) -> TakeoverBooks: ...

    def record_order_fill_sync(self, **fields: Any) -> Any: ...

    def record_position_reduction_fifo_sync(self, **fields: Any) -> Any: ...

    def release_order_reservation_sync(self, **fields: Any) -> Any: ...

    def has_order_reservation_sync(self, instance: Any, client_order_id: str) -> bool: ...

    def load_order_reservation_sync(self, instance: Any, client_order_id: str) -> Any: ...


class TakeoverEmitter(Protocol):
    def emit_sync(self, authority: RunnerFactAuthority, facts: Any) -> Any: ...

    def release_order(self, **fields: Any) -> None: ...


@dataclass(frozen=True, slots=True)
class _Execution:
    """One execution of one of this deployment's orders."""

    order: PlacedOrder
    outcome: OrderOutcome
    trade: VenueTrade
    fill: VenueFill
    # What the order still had to fill once this execution was through.
    leaves: Decimal

    @property
    def source(self) -> str:
        return fill_source_id(_VENUE_SOURCE, self.trade.trade_id)


class BinancePositionTakeover:
    def __init__(
        self,
        *,
        store: TakeoverStore,
        emitter: TakeoverEmitter,
        authority_for: Callable[[Any], RunnerFactAuthority],
        reader_for: Callable[[str, Mapping[str, Any]], BinanceAccountReader],
        clock_ns: Callable[[], int] = time.time_ns,
    ) -> None:
        self._store = store
        self._emitter = emitter
        self._authority_for = authority_for
        self._reader_for = reader_for
        self._clock_ns = clock_ns

    async def settle(
        self, *, verified: Any, runtime_spec: Mapping[str, Any], credential: Mapping[str, Any]
    ) -> None:
        """Return once the books agree with the account; raise when they do not.

        ``LiveTakeoverRefused`` is final. ``LiveTakeoverUnavailable`` says that the account
        could not be read, or kept changing, and nothing was written.
        """
        command = verified.command
        instance = command.deployment_instance_id
        try:
            books = await self._store.load_takeover_books(instance)
        except RunnerStateAuthorityError as error:
            raise _books_unusable(verified, error) from error
        instruments = build_instrument_id_strings(dict(runtime_spec))
        reader = self._reader_for(str(command.trading_mode), credential)
        try:
            decision, outcomes = await asyncio.to_thread(
                self._compare, books, instruments, int(runtime_spec["leverage"]), reader
            )
        except BinanceRefused as error:
            code = "venue_refused" if error.code is None else f"venue_refused_{abs(error.code)}"
            raise LiveTakeoverUnavailable(code, error.retry_after_secs) from error
        except (BinanceRestError, AccountReadingUnsettled) as error:
            raise LiveTakeoverUnavailable(
                _READING_CODES.get(type(error).__name__, "read_failed")
            ) from error
        except TakeoverInputError as error:
            raise LiveTakeoverUnavailable("reading_unusable") from error
        if decision.unsettled:
            raise LiveTakeoverUnavailable("account_changed_while_read")
        if decision.code is not None:
            _log.error(
                "live_takeover_differs",
                deployment_instance_id=str(instance),
                generation=command.generation,
                findings=[f"{row.code}:{row.subject}" for row in decision.findings],
            )
            raise LiveTakeoverRefused(decision.code)
        try:
            await asyncio.to_thread(self._book, verified, books, instruments, outcomes)
        except RunnerStateAuthorityError as error:
            raise _books_unusable(verified, error) from error

    def _compare(
        self,
        books: TakeoverBooks,
        instruments: tuple[str, ...],
        leverage: int,
        reader: BinanceAccountReader,
    ) -> tuple[TakeoverDecision, dict[str, OrderOutcome]]:
        symbols = tuple(_symbol(instrument) for instrument in instruments)
        # Only one instrument can be judged, and the comparison refuses any other number. Until
        # then an order is looked up in the first.
        symbol = symbols[0]
        orders = {_venue_id(order): order for order in books.orders}
        record = DeploymentRecord(
            symbols=symbols,
            settlement_currency=BINANCE_SETTLEMENT_CURRENCY,
            leverage=leverage,
            lots=tuple(
                RecordedLot(_symbol(lot.instrument_id), lot.side, lot.quantity)
                for lot in books.lots
            ),
            orders=tuple(
                RecordedOrder(venue_id, symbol, order.side, order.released)
                for venue_id, order in orders.items()
            ),
        )
        before = reader.account(symbols).value
        outcomes = {
            venue_id: _look_up(reader, symbol, venue_id, order)
            for venue_id, order in orders.items()
        }
        after = reader.account(symbols).value
        decision = decide_takeover(
            record,
            before,
            outcomes,
            after,
            is_recorded=lambda _order, trade: (
                fill_source_id(_VENUE_SOURCE, trade.trade_id) in books.booked
            ),
        )
        return decision, {
            order.client_order_id: outcomes[venue_id] for venue_id, order in orders.items()
        }

    def _book(
        self,
        verified: Any,
        books: TakeoverBooks,
        instruments: tuple[str, ...],
        outcomes: Mapping[str, OrderOutcome],
    ) -> None:
        instance = verified.command.deployment_instance_id
        (instrument,) = instruments
        authority = self._authority_for(verified)
        executions = sorted(
            (
                execution
                for order in books.orders
                for execution in _executions(order, outcomes[order.client_order_id])
            ),
            key=lambda row: (row.fill.time_ms, row.fill.trade_id),
        )
        missing = [row for row in executions if row.source not in books.booked]
        position = books.position_id(instrument)
        if missing and position is None:
            # An execution cannot be booked without the position it belongs to.
            raise LiveTakeoverRefused("backfill_incomplete")
        # Booked before it is signed: a fact that the control plane has and these books lack
        # would be the harder of the two to notice.
        for row in missing:
            self._book_execution(instance, instrument, position, row)
        for row in executions:
            # The outbox takes a fact once: what was signed when its event came is left out.
            self._emitter.emit_sync(authority, _facts(authority, instrument, row))
        for order in books.orders:
            self._close_order(instance, order, outcomes[order.client_order_id])
        _log.info(
            "live_takeover_books_settled",
            deployment_instance_id=str(instance),
            generation=verified.command.generation,
            orders=len(books.orders),
            booked=len(missing),
        )

    def _book_execution(
        self, instance: Any, instrument: str, position: str | None, row: _Execution
    ) -> None:
        notional = row.fill.price * row.fill.quantity
        try:
            if row.order.opens:
                self._store.record_order_fill_sync(
                    event_id=reservation_event_id(
                        instance, "fill", row.source, row.order.client_order_id
                    ),
                    deployment_instance_id=instance,
                    client_order_id=row.order.client_order_id,
                    fill_notional=notional,
                    fill_quantity=row.fill.quantity,
                    position_id=position,
                    instrument_id=instrument,
                    side=row.order.side,
                    leaves_quantity=row.leaves,
                )
            else:
                self._store.record_position_reduction_fifo_sync(
                    event_id=reservation_event_id(instance, "fill_reduce", row.source, position),
                    deployment_instance_id=instance,
                    position_id=position,
                    reduction_notional=notional,
                    reduction_quantity=row.fill.quantity,
                )
        except RunnerPostTradeRiskBreach as breach:
            # The fill is booked and new risk is latched off, as for one that arrives live.
            _log.error(
                "live_takeover_fill_exceeds_policy",
                deployment_instance_id=str(instance),
                client_order_id=row.order.client_order_id,
                reason=str(breach),
            )

    def _close_order(self, instance: Any, order: PlacedOrder, outcome: OrderOutcome) -> None:
        """Let go of an order that ended while nobody listened, and of what it still reserved."""
        if outcome.standing == "resting" or order.released:
            return
        if order.opens and self._still_reserves(instance, order.client_order_id):
            self._store.release_order_reservation_sync(
                event_id=reservation_event_id(
                    instance, "canceled", "found-ended-at-start", order.client_order_id
                ),
                deployment_instance_id=instance,
                client_order_id=order.client_order_id,
                reason="canceled",
            )
        self._emitter.release_order(
            deployment_instance_id=str(instance),
            client_order_id=order.client_order_id,
            released_at_ns=self._clock_ns(),
        )

    def _still_reserves(self, instance: Any, client_order_id: str) -> bool:
        if not self._store.has_order_reservation_sync(instance, client_order_id):
            return False
        reservation = self._store.load_order_reservation_sync(instance, client_order_id)
        return reservation.reserved_notional > 0


_READING_CODES = {
    "BinanceTimeout": "venue_timeout",
    "BinanceUnavailable": "venue_unavailable",
    "BinanceNotOffered": "venue_not_offered",
    "AccountReadingUnsettled": "account_changed_while_read",
}


def _books_unusable(verified: Any, error: Exception) -> LiveTakeoverRefused:
    """What the venue reports does not fit these books. No later attempt would change that."""
    _log.error(
        "live_takeover_books_unusable",
        deployment_instance_id=str(verified.command.deployment_instance_id),
        generation=verified.command.generation,
        reason=str(error),
    )
    return LiveTakeoverRefused("backfill_incomplete")


def _symbol(instrument_id: str) -> str:
    return instrument_id.removesuffix(f".{BINANCE_VENUE}").removesuffix("-PERP")


def _venue_id(order: PlacedOrder) -> str:
    try:
        return venue_client_order_id(order.client_order_id, futures=True)
    except BinanceVenueLedgerError as error:
        # Binance cannot be asked about an order whose name there is not known.
        raise LiveTakeoverRefused("backfill_incomplete") from error


def _look_up(
    reader: BinanceAccountReader, symbol: str, venue_id: str, order: PlacedOrder
) -> OrderOutcome:
    """The order's end, wherever Binance keeps it: ordinary and conditional orders are apart."""
    places = [reader.order_outcome, reader.conditional_order_outcome]
    if order.protective:
        places.reverse()
    for place in places:
        outcome = place(symbol, venue_id).value
        if outcome.standing != "unknown":
            break
    return outcome


def _executions(order: PlacedOrder, outcome: OrderOutcome) -> list[_Execution]:
    rows, filled = [], Decimal(0)
    for trade in sorted(outcome.trades, key=lambda row: int(row.trade_id)):
        if trade.fill is None or outcome.quantity is None:
            raise TakeoverInputError("a trade has nothing to book it by")
        filled += trade.quantity
        rows.append(_Execution(order, outcome, trade, trade.fill, outcome.quantity - filled))
    return rows


def _facts(
    authority: RunnerFactAuthority, instrument: str, row: _Execution
) -> tuple[dict[str, Any], ...]:
    fill = row.fill
    return order_fill_facts(
        authority,
        venue=BINANCE_VENUE,
        currency=BINANCE_SETTLEMENT_CURRENCY,
        trade_id=row.trade.trade_id,
        client_order_id=row.order.client_order_id,
        venue_order_id=str(fill.order_id),
        instrument=instrument,
        side=fill.side.upper(),
        quantity=format(fill.quantity, "f"),
        price=format(fill.price, "f"),
        average_price=format(fill.price, "f"),
        fee=format(fill.fee, "f"),
        fee_currency=fill.fee_asset,
        order_type=row.outcome.order_type or "unknown",
        liquidity="MAKER" if fill.maker else "TAKER",
        occurred_at=render_utc_nanos(fill.time_ms * 1_000_000),
    )


__all__ = ["BinancePositionTakeover"]
