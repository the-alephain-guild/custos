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
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping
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
from custos.core.runtime_authority import RuntimeAuthorityError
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
    VenueAccount,
    VenueFill,
    VenueTrade,
    check_after_start,
    decide_takeover,
)
from custos.engines.nautilus.venue_binance import BINANCE_VENUE, build_instrument_id_strings

_log = get_logger("custos.binance-position-takeover")

_VENUE_SOURCE = "venue"
# How often the running node is compared, and how far apart: a stop may be filling meanwhile.
_POST_START_READINGS = 3
_POST_START_WAIT_SECS = 3.0


class TakeoverStore(Protocol):
    async def load_takeover_books(self, deployment_instance_id: Any) -> TakeoverBooks: ...

    def record_order_fill_sync(self, **fields: Any) -> Any: ...

    def record_position_reduction_fifo_sync(self, **fields: Any) -> Any: ...

    def release_order_reservation_sync(self, **fields: Any) -> Any: ...

    def has_order_reservation_sync(self, instance: Any, client_order_id: str) -> bool: ...

    def load_order_reservation_sync(self, instance: Any, client_order_id: str) -> Any: ...


class TakeoverEmitter(Protocol):
    def check_replayed_facts_sync(self, authority: RunnerFactAuthority, facts: Any) -> None: ...

    def emit_sync(self, authority: RunnerFactAuthority, facts: Any) -> Any: ...

    def release_order(self, **fields: Any) -> None: ...


class TakeoverHost(Protocol):
    def takeover_protection_confirmed(
        self, instance: str, confirmed: Callable[[Any], bool]
    ) -> bool: ...

    def engine_positions(self, instance: str) -> tuple[tuple[str, str, Decimal], ...]: ...

    def enter_reduce_only(self, instance: str, identity: Any) -> None: ...

    def finish_takeover(self, instance: str) -> None: ...


class TakeoverLogs(Protocol):
    def emit_sync(self, authority: RunnerFactAuthority, **fields: Any) -> Any: ...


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
        host: TakeoverHost,
        continue_release: Callable[[Any], Awaitable[Any]],
        logs: TakeoverLogs,
        clock_ns: Callable[[], int] = time.time_ns,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._store = store
        self._emitter = emitter
        self._authority_for = authority_for
        self._reader_for = reader_for
        self._host = host
        self._continue_release = continue_release
        self._logs = logs
        self._clock_ns = clock_ns
        self._sleep = sleep
        self._confirmed: dict[str, tuple[Any, VenueAccount]] = {}

    async def settle(
        self, *, verified: Any, runtime_spec: Mapping[str, Any], credential: Mapping[str, Any]
    ) -> VenueAccount:
        """Return the account once the books agree with it; raise when they do not.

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
            decision, outcomes, account = await asyncio.to_thread(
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
        except (RunnerStateAuthorityError, RuntimeAuthorityError) as error:
            raise _books_unusable(verified, error) from error
        return account

    async def differences(
        self, *, verified: Any, runtime_spec: Mapping[str, Any], credential: Mapping[str, Any]
    ) -> tuple[str, ...]:
        """What the running node, the account and the books disagree on now.

        A fill on its way to the engine shows as a difference too, so a reading that does not
        agree is taken again, and one that does is enough. Fills the books missed are booked,
        as before a start.
        """
        found: tuple[str, ...] = ()
        for attempt in range(1, _POST_START_READINGS + 1):
            try:
                account = await self.settle(
                    verified=verified, runtime_spec=runtime_spec, credential=credential
                )
                instance = verified.command.deployment_instance_id
                found = await self._compare_with_engine(instance, runtime_spec, account)
                # Recovery itself must remain available in reduce-only mode even
                # if protection is lost. Check cover before lifting that hold.
                if not found and not self._host.takeover_protection_confirmed(
                    str(instance), _observed_stops(account)
                ):
                    found = ("position_protection_unconfirmed",)
            except (LiveTakeoverRefused, LiveTakeoverUnavailable) as error:
                found = (str(error),)
            if not found:
                break
            if attempt < _POST_START_READINGS:
                await self._sleep(_POST_START_WAIT_SECS)
        return found

    async def begin(self, *, verified: Any, restart_count: int) -> None:
        """Say that the engine starts on a position this runner did not see it open."""
        await asyncio.to_thread(
            self._sign, verified, "INFO", "live_takeover_started", {"restart_count": restart_count}
        )

    async def confirm(
        self, *, verified: Any, runtime_spec: Mapping[str, Any], credential: Mapping[str, Any]
    ) -> None:
        """Show that the running node holds what the account does, then continue the release.

        The node may send nothing until :meth:`finish`. When this returns the deployment is
        reduce-only, in the store and at the node's order gate. The same refusals as from
        :meth:`settle` apply, and those of the continuity.
        """
        command = verified.command
        instance = command.deployment_instance_id
        fields = {"verified": verified, "runtime_spec": runtime_spec, "credential": credential}
        for attempt in range(1, _POST_START_READINGS + 1):
            try:
                account = await self.settle(**fields)
                found = await self._compare_with_engine(instance, runtime_spec, account)
            except (LiveTakeoverRefused, LiveTakeoverUnavailable) as error:
                if attempt == _POST_START_READINGS or not _may_settle(error):
                    raise _after_start(error) from error
                found = (str(error),)
            if not found:
                break
            _log.warning(
                "live_takeover_node_differs",
                deployment_instance_id=str(instance),
                generation=command.generation,
                attempt=attempt,
                findings=list(found),
            )
            if attempt == _POST_START_READINGS:
                raise LiveTakeoverRefused("post_start_mismatch")
            await self._sleep(_POST_START_WAIT_SECS)
        try:
            identity = await self._continue_release(instance)
        except TimeoutError as error:
            raise LiveTakeoverRefused("continuity_timeout") from error
        except RunnerStateAuthorityError as error:
            _log.error(
                "live_takeover_continuity_unproven",
                deployment_instance_id=str(instance),
                generation=command.generation,
                reason=str(error),
            )
            raise LiveTakeoverRefused("continuity_unproven") from error
        self._host.enter_reduce_only(str(instance), identity)
        self._confirmed[str(instance)] = (identity, account)

    async def finish(self, *, verified: Any) -> None:
        """Let the node trade within reduce-only. Called once it is recorded as ready."""
        instance = str(verified.command.deployment_instance_id)
        identity, account = self._confirmed.pop(instance)
        self._host.finish_takeover(instance)
        fields = {
            "takeover_id": str(identity),
            "reduce_only": True,
            "positions": {row.symbol: format(row.quantity, "f") for row in account.positions},
        }
        try:
            await asyncio.to_thread(self._sign, verified, "WARN", "live_takeover_completed", fields)
        except Exception as error:  # noqa: BLE001 - the node runs on and is guarded already
            _log.error(
                "live_takeover_completed_unsigned",
                deployment_instance_id=instance,
                error_type=type(error).__name__,
                **fields,
            )

    def _sign(self, verified: Any, level: str, event: str, fields: Mapping[str, Any]) -> None:
        instance = verified.command.deployment_instance_id
        self._logs.emit_sync(
            self._authority_for(verified),
            level=level,
            component="custos.live_takeover",
            message=event,
            structured_fields=dict(fields),
            correlation_id=instance,
        )

    async def _compare_with_engine(
        self, instance: Any, runtime_spec: Mapping[str, Any], account: VenueAccount
    ) -> tuple[str, ...]:
        books = await self._store.load_takeover_books(instance)
        held = self._host.engine_positions(str(instance))
        symbols = tuple(_symbol(row) for row in build_instrument_id_strings(dict(runtime_spec)))
        found = [
            f"{row.code}:{row.subject}"
            for row in check_after_start(
                symbols,
                engine=_net(symbols, ((_symbol(row[1]), row[2]) for row in held)),
                venue=account,
                held=_net(
                    symbols,
                    (
                        (
                            _symbol(lot.instrument_id),
                            lot.quantity if lot.side == "buy" else lot.quantity.copy_negate(),
                        )
                        for lot in books.lots
                    ),
                ),
            )
        ]
        # A close is booked against the position the engine names. Under another name it
        # would find no lots, however well the quantities agree.
        named = {position_id for position_id, _instrument, _quantity in held}
        found += [
            f"position_unknown_to_engine:{position_id}"
            for position_id in sorted({lot.position_id for lot in books.lots} - named)
        ]
        return tuple(found)

    def _compare(
        self,
        books: TakeoverBooks,
        instruments: tuple[str, ...],
        leverage: int,
        reader: BinanceAccountReader,
    ) -> tuple[TakeoverDecision, dict[str, OrderOutcome], VenueAccount]:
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
        by_order = {order.client_order_id: outcomes[venue_id] for venue_id, order in orders.items()}
        return decision, by_order, after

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
        # A matching net position does not prove that earlier executions agree.
        # Check the whole reading before a later stop can consume a disputed lot.
        batches = [_facts(authority, instrument, row) for row in executions]
        self._emitter.check_replayed_facts_sync(
            authority, [fact for batch in batches for fact in batch]
        )
        # Booked before it is signed: a fact that the control plane has and these books lack
        # would be the harder of the two to notice.
        for row in missing:
            self._book_execution(instance, instrument, position, row)
        for batch in batches:
            # The outbox takes a fact once: what was signed when its event came is left out.
            self._emitter.emit_sync(authority, batch)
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


def _may_settle(error: LiveTakeoverRefused | LiveTakeoverUnavailable) -> bool:
    """Whether another reading could end otherwise. A stop that is filling moves the position,
    and its trades can be listed a moment later than the position changes."""
    return isinstance(error, LiveTakeoverUnavailable) or error.code.value in {
        "position_mismatch",
        "backfill_incomplete",
    }


def _after_start(
    error: LiveTakeoverRefused | LiveTakeoverUnavailable,
) -> LiveTakeoverRefused | LiveTakeoverUnavailable:
    if isinstance(error, LiveTakeoverRefused) and error.code.value == "position_mismatch":
        return LiveTakeoverRefused("post_start_mismatch")
    return error


def _observed_stops(account: VenueAccount) -> Callable[[Any], bool]:
    counts = Counter(order.venue_id for order in account.open_orders)
    stops = {
        order.venue_id: order
        for order in account.open_orders
        if order.stop is not None and counts[order.venue_id] == 1
    }

    def confirmed(order: Any) -> bool:
        name = venue_client_order_id(str(order.client_order_id), futures=True)
        observed = stops.get(name)
        if observed is None or observed.stop is None:
            return False
        stop = observed.stop
        return (
            observed.symbol == _symbol(str(order.instrument_id))
            and str(stop.order_id) == str(order.venue_order_id)
            and stop.side == str(order.side).rpartition(".")[2].lower()
            and stop.order_type == str(order.order_type).rpartition(".")[2]
            and stop.reduce_only == order.is_reduce_only
            and (stop.remaining is None or stop.remaining == Decimal(str(order.leaves_qty)))
            and (stop.trigger is None or stop.trigger == Decimal(str(order.trigger_price)))
        )

    return confirmed


def _net(symbols: tuple[str, ...], rows: Iterable[tuple[str, Decimal]]) -> dict[str, Decimal]:
    totals = dict.fromkeys(symbols, Decimal(0))
    for symbol, quantity in rows:
        totals[symbol] = totals.get(symbol, Decimal(0)) + quantity
    return totals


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
