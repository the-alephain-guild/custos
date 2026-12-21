"""The start's judgement of the slot stops it finds, and what it does with each.

Which way an instrument is judged depends on what the runner declared. With a checkpoint
open, by the checkpoint (``adapter.protective_judgement.judge``). In a backtest or
sandbox, by the ids of the orders alone (``ProtectiveStopCoordinator.reclaim``): neither
keeps a position across a restart of the process. In any other run, one that declared
nothing included, a position or a slot order of the strategy's that is there at the
start is quarantined, for nothing says what it is.

By the checkpoint, a start has three stages. Every instrument is judged first, and
nothing is sent meanwhile. Then what the quarantined positions lack is covered
(``coordinators.slot_quarantine``). Then the others are settled: a quarantine confirmed
over is lifted, what is left of a position that closed is cancelled, and slots found as
they were recorded are taken back.

A venue's report of no position is taken as real only where that is known: the runner
declared the reconciliation of this venue confirmed, or an operator confirms the
instrument by hand (``confirm_flat``), which only ends a quarantine with nothing there.
An instrument the checkpoint has as flat too, with nothing resting, needs neither.

A start that fails before it judged anything leaves the slots empty. If a runner then
flattens and gives up, what is still open is quarantined for the rest of the run, by what
the file says of it if it was read, so that what it lacks is covered (``hold_unjudged``).

An instrument the checkpoint knows and the strategy does not trade is reported and its
section kept; so is one the strategy left slot orders on and does not trade any more.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING

from nautilus_trader.common import LogColor
from nautilus_trader.model import ClientOrderId, InstrumentId

from custos_toolkit_nautilus.adapter.coordinators.slot_quarantine import (
    held_position,
    resting_orders,
)
from custos_toolkit_nautilus.adapter.protective_checkpoint import (
    OrderRecord,
    ReplacementRecord,
    SectionRecord,
    SlotRecord,
)
from custos_toolkit_nautilus.adapter.protective_judgement import (
    Finding,
    HeldPosition,
    Judgement,
    Outcome,
    RestingOrder,
    continue_numbering,
    judge,
    judge_without_checkpoint,
    own_slot_orders,
)
from custos_toolkit_nautilus.adapter.protective_order_ids import owner_token, parse_slot_order_id
from custos_toolkit_nautilus.adapter.protective_replacement import RunEnvironment
from custos_toolkit_nautilus.adapter.protective_slots import (
    GuardSent,
    ProtectiveSlot,
    Replacement,
    SlotKind,
)
from custos_toolkit_nautilus.adapter.strategy_core import BlockReason

if TYPE_CHECKING:
    from custos_toolkit_nautilus.adapter.coordinators.protective_stops import (
        ProtectiveStopCoordinator,
    )
    from custos_toolkit_nautilus.adapter.pair_context import PairContext
    from custos_toolkit_nautilus.adapter.trading_strategy import NautilusTradingStrategy


@dataclass(frozen=True)
class _Seen:
    """One instrument as the start finds it, and what it was judged."""

    ctx: PairContext
    section: SectionRecord | None
    held: HeldPosition | None
    orders: tuple[RestingOrder, ...]
    judgement: Judgement


def _records(section: SectionRecord | None) -> dict[str, OrderRecord]:
    if section is None:
        return {}
    return {r.order_id: r for r in (*section.orders, *section.intents, *section.guards)}


def _slot(record: SlotRecord) -> ProtectiveSlot:
    """The slot as recorded. One whose cost is carried keeps its bound: what its entries
    cost was not known when it was written either."""
    carried = record.cost_source == "carried"
    return ProtectiveSlot(
        name=record.name,
        kind=SlotKind(record.kind),
        quantity=record.quantity,
        entry_quantity=record.entry_quantity,
        entry_average=record.entry_average,
        stop_price=record.stop_price,
        fallback_average=record.fallback_average,
        carried_bound=record.carried_bound if carried else None,
        carried_quantity=record.carried_quantity if carried else Decimal("0"),
    )


class SlotRecovery:
    """Dependencies are reached through the strategy and the slot-stop coordinator that
    owns this."""

    def __init__(
        self, strategy: NautilusTradingStrategy, stops: ProtectiveStopCoordinator
    ) -> None:
        self._strategy = strategy
        self._stops = stops

    @property
    def _owner(self) -> str:
        return owner_token(str(self._strategy.strategy_id))

    # ---- the start ---------------------------------------------------------------------

    @property
    def goes_by_ids(self) -> bool:
        """Whether this run judges nothing at its start: it keeps no position across one."""
        declaration = self._strategy.run_declaration
        return declaration is not None and declaration.environment in (
            RunEnvironment.BACKTEST,
            RunEnvironment.SANDBOX,
        )

    def recover(self) -> None:
        """Judge every instrument, then act. One checkpoint event."""
        s = self._strategy
        with s._checkpoint.event():
            if s._checkpoint.active:
                found = [self._judge(ctx) for ctx in s._contexts.values()]
            elif self.goes_by_ids:
                self._recover_by_ids()
                return
            else:
                found = [self._judge_unrecorded(ctx) for ctx in s._contexts.values()]
            self._report_not_traded()
            self._act(found)

    def _recover_by_ids(self) -> None:
        s = self._strategy
        for ctx in s._contexts.values():
            position = self._stops.open_position(ctx)
            if position is not None:
                self._stops.reclaim(ctx, position)
            else:
                self._count_held(ctx)

    def _venue_confirmed(self) -> bool:
        s = self._strategy
        return s._reconciliation_confirmed == str(s.config.trading.connector)

    def _judge(self, ctx: PairContext) -> _Seen:
        keeper = self._strategy._checkpoint
        section = keeper.section_at_start(ctx)
        held, orders = self._venue_state(ctx, section)
        return _Seen(
            ctx,
            section,
            held,
            orders,
            judge(
                section,
                held,
                orders,
                confirmed=self._venue_confirmed(),
                readable=keeper.readable or keeper.kept_over_reset(ctx),
            ),
        )

    def _judge_unrecorded(self, ctx: PairContext) -> _Seen:
        held, orders = self._venue_state(ctx, None)
        return _Seen(
            ctx, None, held, orders, judge_without_checkpoint(held, orders, owner=self._owner)
        )

    def _venue_state(
        self, ctx: PairContext, section: SectionRecord | None
    ) -> tuple[HeldPosition | None, tuple[RestingOrder, ...]]:
        position = self._stops.open_position(ctx)
        return (
            None if position is None else held_position(position),
            tuple(resting_orders(self._strategy, ctx, _records(section))),
        )

    def _act(self, found: list[_Seen]) -> None:
        keeper = self._strategy._checkpoint
        for seen in found:
            if seen.judgement.outcome is Outcome.QUARANTINE:
                self._quarantine(seen)
        keeper.guard_quarantined()
        for seen in found:
            outcome = seen.judgement.outcome
            if outcome is Outcome.RESTORE:
                self._restore(seen)
                continue
            if outcome is Outcome.RELEASE:
                keeper.release(seen.ctx, "it is confirmed flat and nothing rests")
            elif outcome is Outcome.CLOSED:
                self._close(seen)
            if outcome is not Outcome.QUARANTINE:
                self._count_held(seen.ctx)

    def _count_held(self, ctx: PairContext) -> None:
        """Count what the venue holds, whose cost it does not say. A holding too small to
        be sold is no position, and a fill adds to it all the same."""
        positions = self._strategy.cache.positions_open(instrument_id=ctx.instrument_id)
        if not positions:
            return
        held = held_position(positions[0])
        if self._stops.open_position(ctx) is None:
            ctx.protective_slots.remainder = held.quantity if held.is_long else -held.quantity
        else:
            ctx.protective_slots.restore_held(
                is_long=held.is_long, quantity=held.quantity, average=None
            )

    def _report_not_traded(self) -> None:
        """Say what is left on instruments this strategy does not trade: nothing is done
        about them, and the checkpoint keeps what it says."""
        s = self._strategy
        known: set[str] = set()
        for section in s._checkpoint.unconfigured_sections():
            known.add(section.instrument_id)
            s.log.error(
                f"[{section.instrument_id}] The slot checkpoint has a section for it "
                f"({section.state}) and this strategy does not trade it; the section is kept "
                "as it is and nothing is done about its orders",
                color=LogColor.RED,
            )
        traded = {str(ctx.instrument_id) for ctx in s._contexts.values()}
        left: dict[str, tuple[InstrumentId, list[str]]] = {}
        for order in s.cache.orders_open():
            parsed = parse_slot_order_id(str(order.client_order_id))
            key = str(order.instrument_id)
            if parsed is None or parsed.owner != self._owner or key in traded | known:
                continue
            left.setdefault(key, (order.instrument_id, []))[1].append(str(order.client_order_id))
        for key, (instrument_id, order_ids) in left.items():
            s.pause(BlockReason.QUARANTINED, instrument_id, Finding.NO_RECORD.value)
            s.log.error(
                f"[{key}] Slot orders of this strategy rest for an instrument it does not "
                f"trade and the checkpoint does not know ({', '.join(sorted(order_ids))}); "
                "they are left as they are and new risk is paused",
                color=LogColor.RED,
            )

    # ---- a start that never judged -------------------------------------------------------

    def hold_unjudged(self) -> None:
        """Quarantine every position open after a start that failed before it judged them, in
        memory only: the next start judges by the file as it is. What rests of the
        strategy's own stops counts as cover. One instrument's failure keeps no other from
        it."""
        s = self._strategy
        contexts = s._pair_context_coordinator.contexts_to_protect()
        s._checkpoint.restore_numbering()
        for ctx in contexts:
            try:
                if s._checkpoint.is_quarantined(ctx):
                    continue
                section = s._checkpoint.section_at_start(ctx)
                held, orders = self._venue_state(ctx, section)
                if held is not None:
                    judgement = Judgement(Outcome.QUARANTINE, Finding.NEVER_JUDGED)
                    self._quarantine(_Seen(ctx, section, held, orders, judgement))
            except Exception as exc:  # noqa: BLE001 — the others must be covered too
                s.log.error(
                    f"[{ctx.pair}] What is held after the failed start could not be read "
                    f"({type(exc).__name__}: {exc}); its position may lack a stop",
                    color=LogColor.RED,
                )

    # ---- fail closed -------------------------------------------------------------------

    def _quarantine(self, seen: _Seen) -> None:
        """Hold ``seen``'s instrument as it is found. Its orders are known to the slots
        from here on, so what the venue says of them is not taken for something else."""
        s = self._strategy
        ctx = seen.ctx
        if seen.judgement.finding is Finding.STILL_QUARANTINED and seen.section is not None:
            s._checkpoint.hold(ctx, seen.section)
        else:
            s._checkpoint.quarantine(
                ctx,
                seen.judgement.reason,
                found=own_slot_orders(seen.orders, self._owner),
                unjudged=(
                    seen.section if seen.judgement.finding is Finding.NEVER_JUDGED else None
                ),
            )
        if self._recorded_is_gone(seen):
            s._checkpoint.position_ended(ctx)
        self._know_orders(seen)
        self._continue_numbering(seen)
        self._count_held(ctx)

    def _recorded_is_gone(self, seen: _Seen) -> bool:
        """Whether the venue is known to hold the recorded position no more: it holds one on
        the other side, or none, and that report is confirmed."""
        if seen.held is None:
            return self._venue_confirmed()
        then = None if seen.section is None else seen.section.position
        return then is not None and (then.side == "LONG") != seen.held.is_long

    def _know_orders(self, seen: _Seen) -> None:
        """Give the slots the strategy's orders that rest, each as the checkpoint has it;
        one it does not have is what its id says."""
        slots = seen.ctx.protective_slots
        known = _records(seen.section)
        guards = {r.order_id for r in seen.section.guards} if seen.section is not None else set()
        own = {record.order_id: record for record in own_slot_orders(seen.orders, self._owner)}
        for key in sorted({order.order_id for order in seen.orders} & (set(known) | set(own))):
            record = known.get(key) or own[key]
            order_id = ClientOrderId(key)
            if key in guards:
                slots.attach_guard(
                    order_id, GuardSent(record.side, record.order_type, record.quantity)
                )
                continue
            slots.attach_order(record.slot, order_id, record.quantity)
            if record.state == "superseded":
                slots.superseded.add(order_id)
            elif record.state == "retired":
                slots.retire_order(order_id)
        self._strategy._checkpoint.adopt_cancels(
            record.order_id for record in known.values() if record.cancel_requested
        )

    def _continue_numbering(self, seen: _Seen) -> None:
        """Number slot orders above everything seen, in the cycle of the position held;
        the next position opens its own."""
        for record in own_slot_orders(seen.orders, self._owner):
            parsed = parse_slot_order_id(record.order_id)
            if parsed is not None:
                self._stops.raise_cycle_floor(parsed.cycle)
        numbering = continue_numbering(seen.section, seen.orders, self._owner)
        if seen.held is not None and numbering is not None:
            cycle, sequence = numbering
            seen.ctx.protective_slots.adopt_cycle(cycle, sequence)
            self._stops.raise_cycle_floor(cycle)

    # ---- a position that closed ----------------------------------------------------------

    def _close(self, seen: _Seen) -> None:
        """The position closed while the process was down: what is left of its stops goes.
        Like after a close the venue reports, that does not wait for a write."""
        s = self._strategy
        ctx = seen.ctx
        self._know_orders(seen)
        slots = ctx.protective_slots
        left = slots.tracked_order_ids()
        for order_id in left:
            slots.hold_retired(order_id)
        with s._checkpoint.cancels_exempt(ctx.instrument_id, left):
            for order_id in left:
                self._stops._cancel(ctx, order_id)
        slots.clear()
        if left:
            s.log.warning(
                f"[{ctx.pair}] The position closed while the process was down; "
                f"{len(left)} of its slot orders still rest and are cancelled",
                color=LogColor.YELLOW,
            )

    # ---- everything as recorded ----------------------------------------------------------

    def _restore(self, seen: _Seen) -> None:
        """Take the slots back as recorded and go on from where the process stopped."""
        s = self._strategy
        ctx, section = seen.ctx, seen.section
        if section is None or section.position is None or seen.held is None:
            raise RuntimeError(f"nothing to take back for {ctx.pair}")
        slots = ctx.protective_slots
        slots.restore_held(
            is_long=section.position.side == "LONG",
            quantity=section.position.quantity,
            average=section.position.average,
        )
        for slot_record in section.slots:
            slots.restore_slot(_slot(slot_record))
        self._know_orders(seen)
        self._continue_numbering(seen)
        known = _records(section)
        for replacement in section.replacements:
            self._continue_replacement(ctx, replacement, known)
        for record in known.values():
            self._continue_cancel(ctx, record)
        self._stops._check_oversize(ctx, seen.held.quantity)
        for slot in slots.all_slots():
            self._stops._cover(ctx, slot.name)
        s.log.warning(
            f"[{ctx.pair}] Slot stops taken back as recorded: "
            + ", ".join(
                f"{slot.name} at {slot.stop_price} for {slot.quantity}"
                for slot in slots.all_slots()
            ),
            color=LogColor.YELLOW,
        )

    def _continue_replacement(
        self, ctx: PairContext, record: ReplacementRecord, known: Mapping[str, OrderRecord]
    ) -> None:
        """A replacement the stop interrupted. Its new stop rests, so it takes over, unless
        it was given up: then the old ones stay and it is the new one that goes."""
        slots = ctx.protective_slots
        incoming = ClientOrderId(record.incoming)
        order = known.get(record.incoming)
        if record.abandoned or (order is not None and order.cancel_requested):
            slots.retire_order(incoming)
            self._stops._cancel(ctx, incoming, abandoning=True)
            return
        retiring = tuple(ClientOrderId(key) for key in record.retiring)
        slots.end_replacement(record.slot)
        replacement = Replacement(
            incoming=incoming,
            price=record.price,
            retiring=retiring,
            started_ns=record.started_ns,
            queued=(
                None
                if record.queued_price is None
                else (record.queued_price, record.queued_loosen_reason)
            ),
        )
        slots.begin_replacement(record.slot, replacement)
        self._stops._take_over(ctx, record.slot, replacement)

    def _continue_cancel(self, ctx: PairContext, record: OrderRecord) -> None:
        """An order that was being let go of is cancelled again; one that a replacement
        going on now cancels itself is left to it."""
        slots = ctx.protective_slots
        order_id = ClientOrderId(record.order_id)
        owner = slots.owner_of(order_id)
        if any(order_id in r.retiring for r in slots.replacements().values()):
            return
        if owner is not None and not record.cancel_requested and order_id not in slots.superseded:
            return
        if owner is not None and order_id not in slots.superseded:
            slots.retire_order(order_id)
        self._stops._cancel(ctx, order_id)

    # ---- an operator's word ----------------------------------------------------------------

    def confirm_flat(self, instrument_id: InstrumentId) -> bool:
        """An operator confirms that ``instrument_id`` has no position and no slot order
        left at the venue. Lifts its quarantine if that is also what the cache shows, and
        returns whether it did."""
        s = self._strategy
        ctx = s._contexts.get(instrument_id)
        if ctx is None or not s._checkpoint.is_quarantined(ctx):
            s.log.warning(
                f"[{instrument_id}] Confirmed flat by hand, but it is not quarantined; "
                "nothing is changed",
                color=LogColor.YELLOW,
            )
            return False
        with s._checkpoint.event():
            section = s._checkpoint.quarantined_section(ctx)
            held, orders = self._venue_state(ctx, section)
            if judge(section, held, orders, confirmed=True).outcome is not Outcome.RELEASE:
                what = "a position is open" if held is not None else "protective orders rest"
                s.log.error(
                    f"[{ctx.pair}] Confirmed flat by hand, but {what}; it stays quarantined",
                    color=LogColor.RED,
                )
                return False
            ctx.protective_slots.clear()
            self._count_held(ctx)
            s._checkpoint.release(ctx, "an operator confirmed it flat and nothing rests")
        return True
