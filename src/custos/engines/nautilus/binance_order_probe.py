"""One confirmed USDT perpetual probe. Cancellation remains available on admission loss."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, localcontext
from typing import Any

from custos.core.managed_probe import FinalObservation, ManagedProbe
from custos.core.order_probe_evidence import _confirmed_approval, _positive, _time
from custos.core.order_probe_execution import Execution, Order, OrderRead, ProbeRefused, Proposal
from custos.core.order_probe_rehearsal import VenueSnapshot, allows_probe_order
from custos.core.probe_fence import ProbeFence, ProbeLease
from custos.core.probe_risk import ProbeRisk
from custos.core.runner_fact import RunnerStateAuthorityError
from custos.core.venue_proxy import venue_proxy_from_environment
from custos.engines.nautilus.binance_account_reader import (
    AccountReadingUnsettled,
    BestPrices,
    BinanceAccountReader,
    SymbolRules,
    VenueClock,
    VenueOrder,
)
from custos.engines.nautilus.binance_key_restrictions import (
    BinanceKeyRestrictionsError,
    BinanceKeyRestrictionsReader,
)
from custos.engines.nautilus.binance_rest import BinanceRestClient, BinanceRestError, RestLimits


def _require(value: bool) -> None:
    if not value:
        raise ProbeRefused("probe account, order or approval differs")


def _amount(value: Decimal) -> str:
    _require(value.is_finite())
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _ms(t: datetime) -> int:
    return (t - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(milliseconds=1)


def _terms(
    rules: SymbolRules, book: BestPrices, mark: Decimal, side: str
) -> tuple[Decimal, Decimal, Decimal]:
    """Stay one tick inside the venue band. Round toward the book only to the next legal tick."""
    with localcontext() as ctx:
        ctx.prec = 96
        tick, lot, minimum = rules.tick_size, rules.quantity_step, rules.smallest_notional
        _require(
            rules.status == "TRADING"
            and side in ("buy", "sell")
            and 0 < book.bid < book.ask
            and tick > 0
            and lot > 0
            and 0 < minimum <= 10
            and mark > 0
            and min(book.bid_quantity, book.ask_quantity) > 0
        )
        lower = max(rules.lowest_price, mark * rules.sell_price_multiplier) + tick
        upper = min(rules.highest_price, mark * rules.buy_price_multiplier) - tick
        if side == "buy":
            reference = book.bid
            edge = max(lower, reference * Decimal("0.95"))
            price = (edge / tick).to_integral_value(rounding=ROUND_CEILING) * tick
            distance = reference - price
        else:
            reference = book.ask
            edge = min(upper, reference * Decimal("1.05"))
            price = (edge / tick).to_integral_value(rounding=ROUND_FLOOR) * tick
            distance = price - reference
        _require(0 < lower <= price <= upper and distance >= reference * Decimal("0.01"))
        # Use a conservative bound representable in the existing decimal contract.
        offset = (abs(reference - edge) / reference).quantize(
            Decimal("1e-28"), rounding=ROUND_FLOOR
        )
        if reference * offset < distance:
            # The exact boundary can be a repeating decimal with a price on the
            # final permitted tick. Never round it toward a wider offset.
            price += tick if side == "buy" else -tick
        quantity = (max(minimum / price, rules.smallest_quantity) / lot).to_integral_value(
            rounding=ROUND_CEILING
        ) * lot
        _require(
            lower <= price <= upper
            and rules.smallest_quantity <= quantity <= rules.largest_quantity
            and minimum <= price * quantity <= 2 * minimum
        )
        _positive(_amount(price * quantity))
        return price, quantity, offset


@dataclass(frozen=True, repr=False)
class BinanceProbeHost:
    fence: ProbeFence
    scope_id: str
    admission: Callable[[], bool]
    risk: ProbeRisk | None

    def has_live_instance(self, binance_uid: str) -> bool:
        return self.fence.busy(self.scope_id, binance_uid)

    def pending(self, approval_id: str) -> bool:
        return self.fence.pending(approval_id)

    def process(self, job: Execution, approval: dict[str, Any]) -> str:
        import os

        v = job.authority
        e = job.expected
        _require(
            self.scope_id == e.credential_scope_id == str(v.scope_id)
            and self.fence.database == v.database
            and self.fence.machine_key_id == v.client.credential.machine_key_id
        )
        doc = _confirmed_approval(approval, v.control, e)
        _require(doc["instrument_id"] == f"{v.symbol}-PERP.BINANCE")
        with self.fence.claim(e) as lease:
            credential = v.vault.decrypt(self.scope_id)
            _require(
                credential.get("scope_digest") == e.credential_scope_digest
                and credential.get("permission_scope") == "trade_no_withdraw"
            )
            proxy = venue_proxy_from_environment(os.environ)
            client = BinanceRestClient(
                trading_mode="live",
                credential=credential,
                proxy=proxy,
                limits=RestLimits(
                    connect_secs=3, read_secs=5, total_secs=5, receive_window_ms=5000
                ),
            )
            venue = BinanceProbeVenue(
                job,
                approval,
                lease,
                client,
                BinanceAccountReader(client.reads(), whole_secs=15),
                lambda: BinanceKeyRestrictionsReader(credential, proxy=proxy).read(),
                self.admission,
                self.risk,
            )
            if self.risk is None:
                # Early boot can only reconcile an existing attempt. It has no
                # risk writer and no path to issue either a start or an order.
                job.reconcile(venue)
                return "reconciled"
            result = ManagedProbe(job, venue).advance(approval)
            if result == "handed_off":
                lease.finish(self.risk.release)
            return result


class BinanceProbeVenue:
    def __init__(
        self,
        job: Execution,
        approval: dict[str, Any],
        lease: ProbeLease,
        client: BinanceRestClient,
        reader: BinanceAccountReader,
        restrictions: Callable[[], object],
        admission: Callable[[], bool],
        risk: ProbeRisk | None,
    ):
        self.job = job
        self.approval = approval
        self.lease = lease
        self.client = client
        self.reader = reader
        self.restrictions = restrictions
        self.admission = admission
        self.risk = risk
        self.symbol = job.authority.symbol
        self.doc = _confirmed_approval(approval, job.authority.control, job.expected)
        _require(
            client.trading_mode == "live"
            and self.doc["instrument_id"] == f"{self.symbol}-PERP.BINANCE"
            and lease.expected == job.expected
        )
        self.proposal: Proposal | None = None
        self.last: VenueOrder | None = None
        self.quote_time: datetime | None = None

    def has_live_instance(self, binance_uid: str) -> bool:
        _require(binance_uid == self.job.expected.binance_uid)
        return self.lease.check()

    def clock_sample(self) -> VenueClock:
        return self.reader.clock().value

    def _bound(self, instrument: str, client_id: str) -> None:
        _require(
            instrument == self.doc["instrument_id"] and client_id == self.doc["client_order_id"]
        )

    def _uid(self) -> str:
        uid = str(self.reader.account_uid().value)
        _require(uid == self.job.expected.binance_uid)
        return uid

    def _flat(self) -> bool:
        snapshot = self.reader.account([self.symbol]).value
        return (
            not snapshot.positions
            and not snapshot.open_orders
            and snapshot.multi_assets_margin is False
            and snapshot.dual_side_position is False
            and len(snapshot.settings) == 1
            and snapshot.settings[0].symbol == self.symbol
            and snapshot.settings[0].margin_type == "ISOLATED"
            and snapshot.settings[0].leverage == 3
        )

    def observe(self, instrument: str, since: datetime, client_order_id: str) -> Proposal:
        self._bound(instrument, client_order_id)
        _require(
            not self.lease.check()
            and since == _time(self.doc["approved_at"])
            and self.admission() is True
        )
        try:
            return self._observe(since, client_order_id)
        except (
            BinanceRestError,
            BinanceKeyRestrictionsError,
            AccountReadingUnsettled,
            ArithmeticError,
        ):
            raise ProbeRefused("venue preflight unavailable") from None

    def _observe(self, since: datetime, client_id: str) -> Proposal:
        uid = self._uid()
        permissions = self.restrictions()
        _require(self._flat())
        rules = self.reader.symbol_rules(self.symbol).value
        _require(
            rules.symbol == self.symbol
            and self.reader.perpetual_minimum_notional(self.symbol).value == rules.smallest_notional
        )
        _require(self.reader.order(self.symbol, client_id).value is None)
        clock = self.clock_sample()
        _require(0 <= clock.uncertain_ms and abs(clock.ahead_ms) + clock.uncertain_ms <= 30000)
        start = _ms(since) - 30000
        for read in (
            self.reader.orders_between,
            self.reader.conditional_orders_between,
            self.reader.fills_between,
        ):
            _require(not read(self.symbol, start, clock.server_ms).value)
        working = self.reader.working_orders(self.symbol).value
        _require(not working.ordinary and not working.conditional)
        balance = self.reader.available_balance().value
        _require(self._flat())
        mark = self.reader.mark_price(self.symbol).value
        book = self.reader.best_prices(self.symbol).value
        self.quote_time = self.job._now()
        _require(
            abs(book.time_ms - _ms(self.quote_time) - clock.ahead_ms) + clock.uncertain_ms <= 5000
        )
        price, qty, offset = _terms(rules, book, mark, self.doc["side"])
        with localcontext() as ctx:
            ctx.prec = 96
            _require(balance >= price * qty)
        self.proposal = Proposal(
            VenueSnapshot(
                self.doc["instrument_id"],
                uid,
                _amount(book.bid),
                _amount(book.ask),
                _amount(rules.tick_size),
                _amount(rules.quantity_step),
                _amount(rules.smallest_notional),
                _amount(offset),
                clock.ahead_ms,
            ),
            permissions,
            _amount(price),
            _amount(qty),
            True,
            True,
        )
        return self.proposal

    def submit_post_only(self, order: Order) -> None:
        if self.risk is None:
            raise ProbeRefused("recovery cannot place orders")
        self._bound(order.instrument, order.client_order_id)
        p = self.proposal
        if p is None or self.quote_time is None:
            raise ProbeRefused("no verified order proposal")
        now = self.job._now()
        _require(
            order.side == self.doc["side"]
            and order.price == p.price
            and order.quantity == p.quantity
            and order.deadline == _time(self.doc["expires_at"]) - timedelta(seconds=30)
            and allows_probe_order(
                approval=self.approval,
                control=self.job.authority.control,
                expected=self.job.expected,
                restrictions=p.restrictions,
                venue=p.venue,
                price=p.price,
                quantity=p.quantity,
                at=now,
            )
        )
        with self.job._write() as db:
            row = self.job._record(db)
            _require(
                row["confirmation"] is not None
                and row["attempt"] is not None
                and row["stopped"] is None
                and row["closed"] is None
            )
            attempt = json.loads(row["attempt"])
            _require(attempt["price"] == order.price and attempt["quantity"] == order.quantity)
        self.job.authority.require_identity(self.job.expected, now)
        _require(self.admission() is True)
        try:
            self.risk.reserve(self.lease, order.price, order.quantity)
        except RunnerStateAuthorityError:
            self.job._stop("local_rejected", "0", "notional_out_of_bounds")
            raise ProbeRefused("runner policy refused probe notional") from None
        self.lease.arm()
        self.proposal = None
        # Re-evaluate the clock after both durable commits. No retry of POST,
        # even when a failure looks like a request that did not leave the host.
        if self.admission() is not True:
            self.job._stop("local_rejected", "0", "approval_binding_mismatch")
            raise ProbeRefused("admission withdrawn before submission")
        at = self.job._now()
        self.job.authority.require_identity(self.job.expected, at)
        _require(
            self.quote_time <= at <= self.quote_time + timedelta(seconds=5)
            and now <= at < order.deadline
        )
        self.client.send(
            "POST",
            "/fapi/v1/order",
            {
                "symbol": self.symbol,
                "type": "LIMIT",
                "timeInForce": "GTX",
                "side": order.side.upper(),
                "price": order.price,
                "quantity": order.quantity,
                "newClientOrderId": order.client_order_id,
            },
            within_secs=(order.deadline - at).total_seconds(),
        )

    def _read(self, client_id: str) -> OrderRead:
        self.last = None
        _require(self.lease.check())
        uid = self._uid()
        order = self.reader.order(self.symbol, client_id).value
        if order is None:
            raise ProbeRefused("order not found")
        _require(
            order.symbol == self.symbol
            and order.client_order_id == client_id
            and order.order_id > 0
            and order.order_type == "LIMIT"
            and order.time_in_force == "GTX"
            and order.position_side == "BOTH"
            and not order.reduce_only
            and order.side == self.doc["side"]
        )
        with self.job._write() as db:
            row = self.job._record(db)
            attempt = json.loads(row["attempt"])
            _require(
                row["resting_id"] in (None, str(order.order_id))
                and _amount(order.price) == attempt["price"]
                and _amount(order.quantity) == attempt["quantity"]
            )
        self.last = order
        if order.resting:
            # A working order must be cancelled before waiting for trade history.
            count, delta = None, None
            status = "open"
        else:
            end = self.clock_sample().server_ms
            _require(order.created_ms <= order.updated_ms <= end)
            fills = self.reader.order_fills(
                self.symbol, order.order_id, from_ms=order.created_ms, to_ms=end
            ).value
            count = len(fills)
            snapshot = self.reader.account([self.symbol]).value
            delta = _amount(snapshot.net(self.symbol))
            status = {
                "CANCELED": "canceled",
                "EXPIRED": "expired",
                "EXPIRED_IN_MATCH": "expired",
                "FILLED": "filled",
                "REJECTED": "rejected",
            }.get(order.status, "unknown")
        return OrderRead(
            client_id,
            str(order.order_id),
            self.doc["instrument_id"],
            uid,
            status,
            _amount(order.filled),
            count,
            delta,
            order.side,
            _amount(order.price),
            _amount(order.quantity),
            "limit",
            "GTX",
        )

    def lookup(self, instrument: str, client_order_id: str) -> OrderRead:
        self._bound(instrument, client_order_id)
        try:
            return self._read(client_order_id)
        except (BinanceRestError, AccountReadingUnsettled, ArithmeticError):
            raise ProbeRefused("order observation unavailable") from None

    def cancel(self, instrument: str, client_order_id: str) -> None:
        self._bound(instrument, client_order_id)
        order = self.last
        if order is None or not order.resting or order.client_order_id != client_order_id:
            raise ProbeRefused("no resting order observed")
        _require(self.lease.check())
        try:
            self.client.send(
                "DELETE", "/fapi/v1/order", {"symbol": self.symbol, "orderId": order.order_id}
            )
        except BinanceRestError:
            # A cancel timeout can still be followed by a terminal read.
            raise OSError("cancellation not confirmed") from None

    def final_observation(self, instrument: str, client_order_id: str) -> FinalObservation:
        result = self.lookup(instrument, client_order_id)
        last = self.last
        if last is None:
            raise ProbeRefused("missing final order")
        account = self.reader.account([self.symbol]).value
        working = self.reader.working_orders(self.symbol).value
        start = _ms(_time(self.doc["approved_at"])) - 30000
        end = self.clock_sample().server_ms
        history = self.reader.orders_between(self.symbol, start, end).value
        clean = (
            len(history) == 1
            and history[0] == last
            and self._flat()
            and not account.positions
            and not self.reader.conditional_orders_between(self.symbol, start, end).value
            and not self.reader.fills_between(self.symbol, start, end).value
        )
        return FinalObservation(
            result,
            datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=last.created_ms),
            len(account.open_orders) + len(working.ordinary) + len(working.conditional),
            clean,
        )
