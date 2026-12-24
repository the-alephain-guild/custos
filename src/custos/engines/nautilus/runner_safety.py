"""Non-bypass runner notional enforcement at the strategy's outbound edge.

1.x put this behind a wrapped execution client -- the last thing an order passed
before the venue, and therefore a seat every command had to cross whatever sent
it. 2.0 has no such seat for python: ``nautilus_trader.execution`` exposes no
execution-client base to subclass, and ``add_exec_client`` resolves its factory
through a rust registry keyed by the factory's own name, so a python-supplied
factory is refused rather than wrapped. The only interception point left is the
strategy's own submit methods.

That is closer to the source than to the venue, which makes the gate's coverage
an argument rather than a structural fact. Three internal paths reach the
execution engine without passing through here; all three are shut or seen:

* the order manager submits contingent and emulated orders itself, which happens
  only when one of ``manage_contingent_orders`` / ``manage_gtd_expiry`` /
  ``manage_stop`` is on. All three default off, and the host refuses a strategy
  whose config turns one on.
* an order carrying ``emulation_trigger`` or ``exec_algorithm_id`` is routed away
  from the ordinary path -- but it still passes here first, so it is refused here.
* ``market_exit()`` hands the exit to nautilus. It is a public method on the
  strategy, so the gate wraps it too and refuses it.

Refusing means the order is simply not submitted. 2.0 adds an order to the cache
and publishes its initialized event *inside* submit, so an order refused here
never existed -- there is no rejected event to generate and no dangling state to
close. The cost is that nautilus will not say it happened, which is why every
refusal is reported to the runner's own fact sink instead.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from asyncio import get_running_loop
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from functools import partial, wraps
from typing import Any
from uuid import uuid4

from nautilus_trader.model import ClientId, PositionId, PriceType, Quantity

from custos.core.execution_events import ExecutionRefusalRecorder
from custos.core.execution_reservation_store import RunnerOpeningGateClosed
from custos.core.log import get_logger
from custos.core.order_reservation_boundary import (
    ExecutionControlUnavailable,
    OrderGateRefusal,
    ReductionClaims,
    RunnerReservationBoundary,
    RunnerRiskIncreaseFrozenError,
    runner_command_id,
)
from custos.core.reduction_claims import ReductionTarget
from custos.core.runner_fact import RunnerStateAuthorityError
from custos.core.runtime_authority import RuntimeAuthorityError, RuntimeRiskPending
from custos.engines.nautilus.strategy_hooks import StrategyHookUnsupported, install_hook

_log = get_logger("custos.runner_safety")
_POLICY_REJECTION_REASON = "custos_runner_notional_policy_rejected"
_FALLBACK_BREAKER_REJECTION_REASON = "custos_runner_fallback_breaker_frozen"
_SAFETY_BOUNDARY_REJECTION_REASON = "custos_runner_safety_boundary_unavailable"
_CLIENT_ORDER_ID_REJECTION_REASON = "custos_runner_client_order_id_too_long_for_venue"
_ROUTED_AWAY_REJECTION_REASON = "custos_runner_order_would_bypass_the_gate"
_MARKET_EXIT_REJECTION_REASON = "custos_runner_market_exit_bypasses_the_gate"
_NATIVE_PLAIN_CLOSE_REJECTION_REASON = "custos_runner_native_plain_close_bypasses_the_gate"
_BATCH_MODIFY_REJECTION_REASON = "custos_runner_batch_modify_has_no_atomic_reservation"
_CONTROL_REJECTION_REASON = "custos_runtime_control_unavailable"

# The strategy methods the gate wraps. submit_order / submit_order_list / modify_order
# carry risk and are decided on; market_exit is refused outright because nautilus
# performs that exit itself, past this point.
SUBMIT_ORDER = "submit_order"
SUBMIT_ORDER_LIST = "submit_order_list"
MODIFY_ORDER = "modify_order"
MODIFY_ORDERS = "modify_orders"
MARKET_EXIT = "market_exit"
CLOSE_POSITION = "close_position"
CLOSE_ALL_POSITIONS = "close_all_positions"
CANCEL_ORDER = "cancel_order"
CANCEL_ORDERS = "cancel_orders"
CANCEL_ALL_ORDERS = "cancel_all_orders"

# Config switches that let the order manager submit on the strategy's behalf, which
# would go around this gate entirely. All three default to False in 2.0.
BYPASS_CONFIG_SWITCHES = (
    "manage_contingent_orders",
    "manage_gtd_expiry",
    "manage_stop",
)


def _decimal(value: Any, *, field: str) -> Decimal:
    text = str(value).strip().replace("_", "")
    if " " in text:
        text = text.partition(" ")[0]
    try:
        result = Decimal(text)
    except (InvalidOperation, ValueError) as exc:
        raise RuntimeError(f"{field} is not a decimal") from exc
    if not result.is_finite() or result < 0:
        raise RuntimeError(f"{field} must be a finite non-negative decimal")
    return result


def _positive_decimal(value: Any, *, field: str) -> Decimal:
    """A money-path price, which cannot be zero.

    ``_decimal`` accepts zero, which is right for a quantity and wrong for a price:
    a zero price makes every notional zero, and a reservation of zero passes any
    cap there is. Whatever produced it was broken, and reserving against it would
    hide that behind an order that looks free.
    """
    result = _decimal(value, field=field)
    if result <= 0:
        raise RuntimeError(f"{field} must be a positive decimal")
    return result


def _as_native(construct: Callable[[Any], Any], value: Any, *, field: str) -> Any:
    """Hand the native API the type it asks for, without moving money onto floats.

    Amounts stay ``Decimal`` inside this module, but ``instrument.notional_value``
    takes ``Price`` and ``Quantity`` and rejects anything else -- a real instrument
    raises ``TypeError: 'Decimal' object is not an instance of 'Price'``. Our own
    doubles accepted Decimal, which is how that went unnoticed.

    A value that is already the native type is passed through: reconstructing it
    would quantise it a second time.
    """
    if isinstance(value, Decimal | int | str):
        try:
            return construct(Decimal(str(value)))
        except Exception as exc:  # noqa: BLE001 - the field names itself below
            raise RuntimeError(f"{field} cannot be expressed in this instrument") from exc
    return value


class NautilusCachedOrderSemantics:
    """Calculate venue-aware notionals from the canonical Nautilus cache."""

    def __init__(
        self, cache: Any, *, account_model: str = "margin", venue: str | None = None
    ) -> None:
        if account_model not in {"spot", "margin"}:
            raise ValueError("account model must be spot or margin")
        if account_model == "spot" and not venue:
            raise ValueError("a spot account model names the venue its cache account is on")
        self._cache = cache
        self._account_model = account_model
        self._venue = venue
        self._account_mismatch_reported: str | None = None

    @property
    def canonical_cache(self) -> Any:
        return self._cache

    def order_notional(self, order: Any) -> Decimal:
        if order.is_quote_quantity:
            return _decimal(order.quantity, field="quote order quantity")
        return self._instrument_notional(
            order.instrument_id,
            order.quantity,
            self._order_price(order),
        )

    def papertrade_reduction_target(
        self, intent: Any, *, account_id: str, client_id: str
    ) -> ReductionTarget:
        order = intent.order
        if order.is_reduce_only is not True or order.is_quote_quantity is not False:
            raise RuntimeAuthorityError(
                "Papertrade reduction requires a base-quantity reduce-only order"
            )
        if intent.client_id is not None and str(intent.client_id) != client_id:
            raise RuntimeAuthorityError("reduction routes to another execution client")
        params = intent.params
        explicit = intent.position_id
        explicit_target = None
        if explicit is not None:
            if not isinstance(explicit, PositionId):
                raise RuntimeAuthorityError(
                    "reduction position requires the Native position identifier"
                )
            value = str(explicit)
            if not value.startswith("PT-"):
                raise RuntimeAuthorityError("reduction position is not a Papertrade position")
            explicit_target = self._papertrade_position_number(value[3:])
        parameter_target = (
            self._papertrade_position_number(params["papertrade_position_id"])
            if params is not None and "papertrade_position_id" in params
            else None
        )
        if (
            explicit_target is not None
            and parameter_target is not None
            and explicit_target != parameter_target
        ):
            raise RuntimeAuthorityError("reduction target parameters disagree")
        target = explicit_target if explicit_target is not None else parameter_target
        if target is None:
            raise RuntimeAuthorityError("Papertrade reduction requires an explicit position")
        instrument = str(order.instrument_id)
        if not instrument.endswith(".PAPERTRADE"):
            raise RuntimeAuthorityError("reduction instrument is not on Papertrade")
        position_id = "PT-" + target
        matches = [
            position
            for position in self._cache.positions_open(instrument_id=order.instrument_id)
            if str(position.id) == position_id
        ]
        if len(matches) != 1:
            raise RuntimeAuthorityError("reduction target is missing or ambiguous")
        position = matches[0]
        side = _order_side(order)
        if (
            str(position.account_id) != account_id
            or str(position.instrument_id) != instrument
            or position.is_closed is not False
            or type(position.is_long) is not bool
            or type(position.is_short) is not bool
            or position.is_long == position.is_short
            or side != ("sell" if position.is_long else "buy")
        ):
            raise RuntimeAuthorityError("reduction target account, instrument or direction differs")
        quantity = self._exact_reduction_quantity(order.quantity)
        if quantity != self._exact_reduction_quantity(position.quantity):
            raise RuntimeAuthorityError(
                "Papertrade reduction requires the complete position quantity"
            )
        try:
            encoded = json.dumps(
                params, sort_keys=True, separators=(",", ":"), allow_nan=False
            ).encode()
        except (TypeError, ValueError):
            raise RuntimeAuthorityError("reduction parameters require finite JSON values") from None
        return ReductionTarget(
            account_id,
            client_id,
            position_id,
            instrument,
            "SELL" if side == "sell" else "BUY",
            quantity,
            hashlib.sha256(encoded).hexdigest(),
        )

    @staticmethod
    def _papertrade_position_number(value: object) -> str:
        if type(value) is not str or re.fullmatch(r"(?:0|[1-9][0-9]{0,77})", value) is None:
            raise RuntimeAuthorityError("Papertrade position number is not canonical")
        if int(value) >= 2**256:
            raise RuntimeAuthorityError("Papertrade position number exceeds uint256")
        return value

    @staticmethod
    def _exact_reduction_quantity(value: object) -> Decimal:
        if isinstance(value, Quantity):
            value = value.as_decimal()
        if type(value) is not Decimal or not value.is_finite() or value <= 0:
            raise RuntimeAuthorityError("reduction quantity requires a positive exact Decimal")
        return value

    def modified_order_quantity(self, intent: Any) -> Decimal:
        """The quantity a modification would leave in force.

        Taken by asking whether the intent gave one, not by falling through a chain
        of ``or`` -- a modification to quantity zero is a mistake worth surfacing,
        and ``or`` would silently keep the old quantity instead.
        """
        order = self._require_cached_order(intent)
        quantity = intent.quantity if intent.quantity is not None else order.quantity
        return _decimal(quantity, field="modified order quantity")

    def modified_order_is_risk_reducing(
        self,
        intent: Any,
        claims: ReductionClaims | None = None,
    ) -> bool:
        """Whether the order would still only reduce exposure after this modification.

        The judgement has to be made against the order the amendment would leave,
        not the one the cache holds now. Reading the resting quantity here is how a
        legitimate close of a long 1 could be amended to sell 2 and open a short
        without passing the freeze check or reserving anything. The amended order is
        left out of both the cache side and the local claims, and its whole new
        quantity is compared with what the rest leaves.
        """
        order = self._require_cached_order(intent)
        return self._fits_remaining(
            order,
            self.modified_order_quantity(intent),
            claims or ReductionClaims(),
            exclude=str(order.client_order_id),
        )

    def modification_request(self, intent: Any) -> tuple[Decimal, Decimal | None, Decimal | None]:
        """Quantity, price and trigger the amendment asks for; what it omits stays as is.

        That is also how the venue adapters fill an omitted field, so a report of the
        amendment's outcome can be compared with these values."""
        order = self._require_cached_order(intent)
        quantity = intent.quantity if intent.quantity is not None else order.quantity
        price = intent.price if intent.price is not None else getattr(order, "price", None)
        trigger = (
            intent.trigger_price
            if intent.trigger_price is not None
            else getattr(order, "trigger_price", None)
        )
        return (
            _decimal(quantity, field="modified order quantity"),
            None if price is None else _decimal(price, field="modified order price"),
            None if trigger is None else _decimal(trigger, field="modified order trigger"),
        )

    @staticmethod
    def update_report(event: Any) -> tuple[Decimal, Decimal | None, Decimal | None]:
        """Quantity, price and trigger an ``OrderUpdated`` reports."""
        price = event.price
        trigger = event.trigger_price
        return (
            _decimal(event.quantity, field="updated order quantity"),
            None if price is None else _decimal(price, field="updated order price"),
            None if trigger is None else _decimal(trigger, field="updated order trigger"),
        )

    @staticmethod
    def event_is_reconciliation(event: Any) -> bool:
        flag = event.reconciliation
        if type(flag) is not bool:
            raise RuntimeError("order event reconciliation flag is not a boolean")
        return flag

    @staticmethod
    def order_is_reduce_only(order: Any) -> bool:
        return order.is_reduce_only is True

    @staticmethod
    def order_is_pending_update(order: Any) -> bool:
        flag = order.is_pending_update
        if type(flag) is not bool:
            raise RuntimeError("order pending-update flag is not a boolean")
        return flag

    @staticmethod
    def order_is_closed(order: Any) -> bool:
        return bool(order.is_closed)

    @staticmethod
    def order_filled_quantity(order: Any) -> Decimal:
        return _decimal(order.filled_qty, field="order filled quantity")

    def instrument_order_ids(self, instrument_id: Any) -> frozenset[str]:
        """Every order id the cache holds for an instrument, open or not."""
        return frozenset(
            str(order.client_order_id) for order in self._cache.orders(instrument_id=instrument_id)
        )

    def has_open_position(self, instrument_id: Any) -> bool:
        return bool(tuple(self._cache.positions_open(instrument_id=instrument_id)))

    def effective_account_model(self) -> str:
        """The account model the order gate acts on: ``spot`` or ``margin``.

        A connector that settles as margin is margin. One that settles as spot is spot
        only while the cache holds a cash account for its venue; missing, unreadable or
        of another type, it is treated as margin -- the model that lets less out. The
        toolkit reads the same cache account to choose its close form, so the two agree
        wherever the cache can be read."""
        if self._account_model != "spot":
            return "margin"
        observed, is_cash = self._cache_account_type()
        if is_cash:
            return "spot"
        self._report_account_model_differs(observed)
        return "margin"

    def _cache_account_type(self) -> tuple[Any, bool | None]:
        """The type of the venue's account in the cache, and whether that is cash; ``None``
        where the cache has no account or cannot say."""
        try:
            from nautilus_trader.model import AccountType, Venue

            account = self._cache.account_for_venue(Venue(str(self._venue)))
            if account is None:
                return None, None
            return account.account_type, account.account_type == AccountType.CASH
        except Exception:  # noqa: BLE001 - an unreadable account is never cash
            return "unavailable", None

    def false_spot_short(self, instrument_id: Any) -> bool:
        """Whether the cache shows a short on this instrument that the account cannot hold.

        A cash account sells only what it has. The engine books a short there when a sale
        fills that it had no position for, as after a restart that did not recognise the
        coins."""
        return (
            self._account_model == "spot"
            and any(
                bool(position.is_short)
                for position in self._cache.positions_open(instrument_id=instrument_id)
            )
            and self.is_spot()
        )

    def is_spot(self) -> bool:
        """Whether a sale here can only take coins the account has.

        Unlike :meth:`effective_account_model`, an account the cache cannot show is taken
        for the cash account the connector says it is: what is asked with this is whether a
        buy may go out and whether a sale may stay."""
        return self._account_model == "spot" and self._cache_account_type()[1] is not False

    def _report_account_model_differs(self, observed: Any) -> None:
        text = "unavailable" if observed is None else str(observed)
        if text == self._account_mismatch_reported:
            return
        self._account_mismatch_reported = text
        _log.warning(
            "runner_account_model_differs",
            connector_account_model=self._account_model,
            cache_account_type=text,
        )

    def reduction_capacity(
        self,
        instrument_id: Any,
        claims: ReductionClaims,
        *,
        target_order_id: str | None = None,
        ahead: frozenset[str] | None = None,
    ) -> Decimal | None:
        """What is left of the one open position after the closes already resting.

        The resting closes are every not-closed order in the cache on the closing side
        -- whatever strategy and reduce-only flag, ``INITIALIZED`` included -- joined by
        order id with what this boundary claimed; each counts at the larger of its
        cached unfilled quantity and the boundary's claim. ``target_order_id`` is left
        out of both. With ``ahead`` only those orders count, as when a host judges one
        resting order against the ones it already keeps.

        ``None`` means the room cannot be proven: the cache or a relevant order cannot
        be read, the instrument does not hold exactly one position, a relevant order is
        sized in quote currency, a relevant order has an amendment in flight that this
        boundary did not register, or a native close on it went unaccounted."""
        if claims.unprovable:
            return None
        try:
            positions = tuple(self._cache.positions_open(instrument_id=instrument_id))
            if len(positions) != 1:
                return None
            position = positions[0]
            if bool(position.is_closed) or bool(position.is_long) == bool(position.is_short):
                return None
            closing = "sell" if bool(position.is_long) else "buy"
            held = _decimal(position.quantity, field="open position quantity")
            counted: dict[str, Decimal] = {}
            # A claimed order the cache shows open on the other side cannot sell into
            # this position, whatever an amendment of it may still do.
            other_side: set[str] = set()
            for order in self._cache.orders(instrument_id=instrument_id):
                client_order_id = str(order.client_order_id)
                if bool(order.is_closed):
                    continue
                if _order_side(order) != closing:
                    other_side.add(client_order_id)
                    continue
                if client_order_id == target_order_id:
                    continue
                if ahead is not None and client_order_id not in ahead:
                    continue
                if bool(order.is_quote_quantity):
                    return None
                if (
                    self.order_is_pending_update(order)
                    and client_order_id not in claims.registered_modifications
                ):
                    return None
                counted[client_order_id] = self.resting_quantity(order)
            for client_order_id, quantity in claims.by_order.items():
                if client_order_id == target_order_id or client_order_id in other_side:
                    continue
                counted[client_order_id] = max(counted.get(client_order_id, Decimal(0)), quantity)
        except Exception:  # noqa: BLE001 - an unreadable cache proves no room
            return None
        return held - sum(counted.values(), Decimal(0))

    def _fits_remaining(
        self, order: Any, quantity: Decimal, claims: ReductionClaims, *, exclude: str
    ) -> bool:
        """Whether a plain order of ``quantity`` fits in the room the others leave."""
        if self.order_is_reduce_only(order):
            return True
        if _order_side(order) == "buy" and self.is_spot():
            return False  # Whatever short the engine shows, coins are added.
        if bool(order.is_quote_quantity):
            return False
        positions = tuple(self._cache.positions_open(instrument_id=order.instrument_id))
        if len(positions) != 1:
            return False
        position = positions[0]
        if bool(position.is_closed) or str(position.strategy_id) != str(order.strategy_id):
            return False
        side = _order_side(order)
        if not (
            (side == "buy" and bool(position.is_short))
            or (side == "sell" and bool(position.is_long))
        ):
            return False
        room = self.reduction_capacity(order.instrument_id, claims, target_order_id=exclude)
        return room is not None and quantity > 0 and quantity <= room

    def _require_cached_order(self, intent: Any) -> Any:
        order = self._cache.order(intent.client_order_id)
        if order is None:
            raise RuntimeError("modified order is absent from the canonical Nautilus cache")
        return order

    def modified_order_notional(self, intent: Any) -> Decimal:
        """The notional a modification would leave in force.

        The requested quantity and price come from the intent and the rest from the
        cached order, each taken by presence rather than by truth for the reason
        given on :meth:`modified_order_quantity`.
        """
        order = self._require_cached_order(intent)
        quantity = intent.quantity if intent.quantity is not None else order.quantity
        if order.is_quote_quantity:
            return _decimal(quantity, field="modified quote order quantity")
        if intent.price is not None:
            price = intent.price
        elif intent.trigger_price is not None:
            price = intent.trigger_price
        else:
            price = self._order_price(order)
        return self._instrument_notional(order.instrument_id, quantity, price)

    def fill_notional(self, event: Any) -> Decimal:
        return self._instrument_notional(
            event.instrument_id,
            event.last_qty,
            event.last_px,
        )

    def fill_quantity(self, event: Any) -> Decimal:
        return _decimal(event.last_qty, field="fill quantity")

    def cached_order(self, client_order_id: Any) -> Any:
        """What the canonical cache holds for this id, or ``None``."""
        return self._cache.order(client_order_id)

    def fill_leaves_quantity(self, event: Any) -> Decimal | None:
        """The order's still-unfilled quantity once this fill has been applied.

        The execution engine updates the cached order before it publishes the fill,
        so the order read here already accounts for this event. ``None`` means the
        order is not in the cache and the unfilled quantity is unknown; the caller
        then falls back to releasing the reservation by notional.
        """
        order = self._cache.order(event.client_order_id)
        if order is None:
            return None
        return _decimal(order.leaves_qty, field="order leaves quantity")

    def order_instrument_id(self, order: Any) -> str:
        return str(order.instrument_id)

    def order_quantity(self, order: Any) -> Decimal:
        return _decimal(order.quantity, field="order quantity")

    def order_is_risk_reducing(
        self,
        order: Any,
        claims: ReductionClaims | None = None,
    ) -> bool:
        """Whether this order only reduces exposure that is actually still there.

        A reduce-only order does by the venue's guarantee. A plain one does when its
        whole quantity fits in what the closes already resting leave of the position
        (:meth:`reduction_capacity`). Without that each order is judged against the
        whole open position -- so two closes for the full size both read as reducing,
        both skip the freeze check and the reservation, and the second one opens the
        opposite side.
        """
        return self._fits_remaining(
            order,
            _decimal(order.quantity, field="plain close quantity"),
            claims or ReductionClaims(),
            exclude=str(order.client_order_id),
        )

    def resting_quantity(self, order: Any) -> Decimal:
        """What is left to fill of an order that was sent."""
        return _decimal(order.leaves_qty, field="order leaves quantity")

    def resting_order_is_kept(
        self, order: Any, claims: ReductionClaims, *, ahead: frozenset[str]
    ) -> bool:
        """Whether a plain order that was sent only reduces, judged after the orders
        ``ahead`` of it, by what is left of it.

        What it has filled is gone from the position as well, so its whole quantity says
        more than it can still do: a sale of six that sold two of the six held would read as
        one that sells two too many. What is left counts at the larger of the cache's
        unfilled quantity and what the gate claims for it, which covers an amendment the
        venue has not answered. The room is :meth:`reduction_capacity` over the orders
        ``ahead`` and whatever the gate claims for orders the cache does not hold. An order
        sized in quote currency, or with an amendment in flight the gate did not register,
        cannot be proven to fit. Whether an order may go out, or be amended, is still asked
        of its whole quantity, at the gate."""
        client_order_id = str(order.client_order_id)
        if bool(order.is_quote_quantity):
            return False
        if (
            self.order_is_pending_update(order)
            and client_order_id not in claims.registered_modifications
        ):
            return False
        positions = tuple(self._cache.positions_open(instrument_id=order.instrument_id))
        if len(positions) != 1:
            return False
        position = positions[0]
        closing = "sell" if bool(position.is_long) else "buy"
        if (
            bool(position.is_closed)
            or _order_side(order) != closing
            or str(position.strategy_id) != str(order.strategy_id)
        ):
            return False
        in_cache = {
            str(cached.client_order_id)
            for cached in self._cache.orders(instrument_id=order.instrument_id)
            if not bool(cached.is_closed)
        }
        counted = replace(
            claims,
            by_order={
                claimed: quantity
                for claimed, quantity in claims.by_order.items()
                if claimed not in in_cache or claimed in ahead
            },
        )
        room = self.reduction_capacity(
            order.instrument_id, counted, target_order_id=client_order_id, ahead=ahead
        )
        left = max(self.resting_quantity(order), claims.by_order.get(client_order_id, Decimal(0)))
        return room is not None and left <= room

    def order_is_protective_stop(self, order: Any) -> bool:
        """Whether ``order`` is a stop that would close the one open position on its
        instrument: of a stop type, on the closing side, sized in the base currency, not
        being cancelled, and reduce-only or the holder's own."""
        positions = tuple(self._cache.positions_open(instrument_id=order.instrument_id))
        return len(positions) == 1 and self._protects(order, positions[0])

    @staticmethod
    def _protects(order: Any, position: Any) -> bool:
        closing = "sell" if bool(position.is_long) else "buy"
        return (
            "STOP" in str(order.order_type)
            and _order_side(order) == closing
            and not bool(order.is_pending_cancel)
            and not bool(order.is_quote_quantity)
            and (bool(order.is_reduce_only) or str(order.strategy_id) == str(position.strategy_id))
        )

    def position_is_protected(self, position: Any) -> bool:
        """Whether stops that rest at the venue would close all of ``position``.

        One the venue has not answered yet is not known to rest there, one whose cancel is
        under way is about to be gone, and one with an amendment the venue has not answered
        may rest for less than it says. A stop filled in part counts by what is left of it."""
        covered = Decimal(0)
        for order in self._cache.orders_open(instrument_id=position.instrument_id):
            if self._protects(order, position) and not self.order_is_pending_update(order):
                covered += self.resting_quantity(order)
        return covered >= _decimal(position.quantity, field="open position quantity")

    def _reduces_exposure(
        self,
        order: Any,
        quantity: Decimal,
        already_reducing: Decimal,
    ) -> bool:
        """The judgement itself, over a quantity the caller names.

        Submission asks about the order's own quantity; an amendment asks about the
        one it would leave. Same question, different quantity -- so the quantity is
        an argument rather than something read back off the order.
        """
        if bool(order.is_reduce_only):
            return True
        if bool(order.is_quote_quantity):
            return False
        if _order_side(order) == "buy" and self.is_spot():
            return False
        positions = tuple(self._cache.positions_open(instrument_id=order.instrument_id))
        if len(positions) != 1:
            return False
        position = positions[0]
        if bool(position.is_closed):
            return False
        if str(position.strategy_id) != str(order.strategy_id):
            return False
        side = _order_side(order)
        closes_position = (side == "buy" and bool(position.is_short)) or (
            side == "sell" and bool(position.is_long)
        )
        if not closes_position:
            return False
        position_quantity = _decimal(position.quantity, field="open position quantity")
        remaining = position_quantity - already_reducing
        return quantity > 0 and quantity <= remaining

    def event_is_risk_reducing(self, event: Any) -> bool:
        """How a fill on an order this gate did not judge is booked; unchanged by the
        capacity rule, which governs what may leave and not what has already filled."""
        order = self._cache.order(event.client_order_id)
        return order is not None and self._reduces_exposure(
            order, _decimal(order.quantity, field="plain close quantity"), Decimal(0)
        )

    def event_exposure_source_order_id(self, event: Any) -> str | None:
        position_id = getattr(event, "position_id", None)
        position_reader = getattr(self._cache, "position", None)
        position = (
            position_reader(position_id)
            if position_id is not None and callable(position_reader)
            else None
        )
        opening_order_id = getattr(position, "opening_order_id", None)
        return str(opening_order_id) if opening_order_id is not None else None

    @staticmethod
    def event_position_id(event: Any) -> str | None:
        value = getattr(event, "position_id", None)
        return str(value) if value is not None else None

    @staticmethod
    def event_instrument_id(event: Any) -> str | None:
        value = getattr(event, "instrument_id", None)
        return str(value) if value is not None else None

    @staticmethod
    def event_side(event: Any) -> str | None:
        value = getattr(event, "order_side", None)
        return str(value) if value is not None else None

    def _order_price(self, order: Any) -> Any:
        """The price to value this order at, from the first source that has one.

        ``getattr`` here is not defensive: 2.0's order types genuinely differ --
        a market order has neither ``price`` nor ``trigger_price``, a limit order has
        only the first, a stop-market only the second (measured, not assumed). What
        is deliberate is testing each source for presence rather than for truth: a
        price of zero is a broken price, and falling through to the next source would
        value the order off something the venue is not using.
        """
        for source in ("price", "trigger_price"):
            declared = getattr(order, source, None)
            if declared is not None:
                return _positive_decimal(declared, field=f"order {source}")

        mark_reader = getattr(self._cache, "mark_price", None)
        mark = mark_reader(order.instrument_id) if callable(mark_reader) else None
        marked = getattr(mark, "value", mark)
        if marked is not None:
            return _positive_decimal(marked, field="order mark price")

        # A spot venue publishes no mark. The mid needs a quote subscription: SoDEX
        # spot has a book and ticker bid and ask, so a strategy that subscribed to
        # trades alone has no mid there. Its last trade is then the only price there
        # is, and a market order valued off nothing would be refused on every
        # submission.
        mid = self._cache.price(order.instrument_id, PriceType.MID)
        if mid is None:
            last = self._cache.price(order.instrument_id, PriceType.LAST)
            if last is None:
                raise RuntimeError("order has no reliable price")
            return _positive_decimal(last, field="order last trade price")
        return _positive_decimal(mid, field="order mid price")

    def _instrument_notional(
        self,
        instrument_id: Any,
        quantity: Any,
        price: Any,
    ) -> Decimal:
        instrument = self._cache.instrument(instrument_id)
        if instrument is None:
            raise RuntimeError("order instrument is absent from the canonical Nautilus cache")
        return _decimal(
            instrument.notional_value(
                _as_native(instrument.make_qty, quantity, field="order quantity"),
                _as_native(instrument.make_price, price, field="order price"),
            ),
            field="instrument notional",
        )


@dataclass(frozen=True, slots=True)
class OrderRefusal:
    """One order the gate did not let out, and why.

    Nautilus produces no event for these -- a refused order is never submitted and
    therefore never existed as far as it is concerned -- so this is the only record
    that the refusal happened.
    """

    client_order_id: str
    instrument_id: str
    side: str
    reason_code: str


def _copy_native_json(value: Any, *, depth: int = 0) -> Any:
    # Exact builtins exclude custom copy/iteration hooks. The Native API later
    # serializes this tree again, so caller-owned container aliases cannot remain.
    kind = type(value)
    if depth >= 128:
        raise RuntimeAuthorityError("submit params exceed the Native JSON nesting limit")
    if value is None or kind in (str, bool, int):
        return value
    if kind is float and math.isfinite(value):
        return value
    if kind in (list, tuple):
        return [_copy_native_json(item, depth=depth + 1) for item in value]
    if kind is dict and all(type(key) is str for key in value):
        return {key: _copy_native_json(item, depth=depth + 1) for key, item in value.items()}
    raise RuntimeAuthorityError("submit params require plain finite JSON values")


class _SubmitIntent:
    """Capture the Native submit context before reserving or dispatching.

    The detached parameter content and routing arguments are the same values
    passed downstream; mutable caller-owned params cannot change the target
    between the boundary's judgement and Native dispatch.
    """

    __slots__ = (
        "id",
        "order",
        "position_id",
        "client_id",
        "params",
        "dispatch_args",
        "dispatch_kwargs",
    )

    def __init__(
        self, order: Any, args: tuple[Any, ...] = (), kwargs: dict[str, Any] | None = None
    ) -> None:
        kwargs = dict(kwargs or {})
        names = ("position_id", "client_id", "params")
        if len(args) > len(names) or not kwargs.keys() <= set(names):
            raise RuntimeAuthorityError("submit arguments differ from the Native API")
        if any(name in kwargs for name in names[: len(args)]):
            raise RuntimeAuthorityError("submit argument was supplied twice")
        values = {
            name: args[index] if index < len(args) else kwargs.get(name)
            for index, name in enumerate(names)
        }
        if values["params"] is not None and type(values["params"]) is not dict:
            raise RuntimeAuthorityError("submit params must be a Native JSON dictionary")
        values["params"] = _copy_native_json(values["params"])
        self.position_id = values["position_id"]
        self.client_id = values["client_id"]
        self.params = values["params"]
        self.dispatch_args = tuple(values[name] for name in names[: len(args)])
        self.dispatch_kwargs = {name: values[name] for name in kwargs}
        self.order = order
        self.id = uuid4()

    def bind_client_id(self, client_id: ClientId) -> None:
        if not isinstance(client_id, ClientId) or (
            self.client_id is not None
            and (not isinstance(self.client_id, ClientId) or self.client_id != client_id)
        ):
            raise RuntimeAuthorityError("submit selects another Native execution client")
        self.client_id = client_id
        if len(self.dispatch_args) >= 2:
            values = list(self.dispatch_args)
            values[1] = client_id
            self.dispatch_args = tuple(values)
        else:
            self.dispatch_kwargs["client_id"] = client_id


class _SubmitListIntent:
    __slots__ = ("id", "order_list")

    def __init__(self, order_list: Any) -> None:
        self.order_list = order_list
        self.id = uuid4()


class _ModifyIntent:
    """A requested modification, named the way the native API names it.

    The order itself is not carried: 2.0 gives ``modify_order`` an id, and the risk
    semantics reads the order back from the canonical cache. Keeping a passed-in
    object here would mean trusting whatever the caller handed over rather than what
    the engine believes is resting.
    """

    __slots__ = ("client_order_id", "id", "price", "quantity", "trigger_price")

    def __init__(self, client_order_id: Any, quantity: Any, price: Any, trigger_price: Any) -> None:
        self.client_order_id = client_order_id
        self.quantity = quantity
        self.price = price
        self.trigger_price = trigger_price
        self.id = uuid4()


def _serialized_dispatch(method):
    @wraps(method)
    def dispatch(self, *args, **kwargs):
        with ExitStack() as stack:
            try:
                stack.enter_context(self._boundary.dispatch_control())
                if self._startup_check is not None:
                    self._startup_check()
            except RunnerOpeningGateClosed as error:
                stack.close()
                self._dispatch_refusal(method.__name__, args, error.reason_code)
                return False if method.__name__ in {SUBMIT_ORDER, SUBMIT_ORDER_LIST} else None
            except ExecutionControlUnavailable:
                stack.close()
                _log.warning("runner_execution_control_refused", operation=method.__name__)
                self._dispatch_refusal(method.__name__, args, _CONTROL_REJECTION_REASON)
                return False if method.__name__ in {SUBMIT_ORDER, SUBMIT_ORDER_LIST} else None
            except Exception as error:
                stack.close()
                # Unknown boundary failures are visible refusals, never permission
                # and never the normal awaiting-release outcome.
                self._dispatch_refusal(
                    method.__name__, args, self._reservation_refusal_reason(error)
                )
                return False if method.__name__ in {SUBMIT_ORDER, SUBMIT_ORDER_LIST} else None
            # The verdict decides here, outside the try above that would rename a closed
            # gate as an unavailable one. Cancels pass every verdict.
            try:
                if method.__name__ != "cancel":
                    self._boundary.require_order_verdict()
            except RunnerOpeningGateClosed as error:
                stack.close()
                self._dispatch_refusal(method.__name__, args, error.reason_code)
                return False if method.__name__ in {SUBMIT_ORDER, SUBMIT_ORDER_LIST} else None
            except ExecutionControlUnavailable:
                stack.close()
                _log.warning("runner_execution_control_refused", operation=method.__name__)
                self._dispatch_refusal(method.__name__, args, _CONTROL_REJECTION_REASON)
                return False if method.__name__ in {SUBMIT_ORDER, SUBMIT_ORDER_LIST} else None
            except Exception as error:
                stack.close()
                # Unknown boundary failures are visible refusals, never permission
                # and never the normal awaiting-release outcome.
                self._dispatch_refusal(
                    method.__name__, args, self._reservation_refusal_reason(error)
                )
                return False if method.__name__ in {SUBMIT_ORDER, SUBMIT_ORDER_LIST} else None
            return method(self, *args, **kwargs)

    return dispatch


class RunnerSafetyOrderGate:
    """Decides whether an order the strategy is sending may leave.

    Refusal is a return, not an exception: the strategy called a nautilus method
    that returns None, and raising into it would break strategies that are doing
    nothing wrong. What makes a refusal visible is the fact sink, not the call.
    """

    def __init__(
        self,
        *,
        boundary: RunnerReservationBoundary,
        client_order_id_len_limit: int | None,
        on_refusal: Callable[[OrderRefusal], None] | None = None,
        client_order_id_validator: Callable[[str], bool] | None = None,
        on_recording_failure: Callable[[str], None] | None = None,
        startup_check: Callable[[], None] | None = None,
    ) -> None:
        self._boundary = boundary
        # Required rather than defaulted: the cap belongs to the venue this deployment
        # trades on, and both possible defaults are a claim about a venue -- one venue's
        # measured number applied to another, or no cap at all.
        self._client_order_id_len_limit = client_order_id_len_limit
        self._on_refusal = on_refusal
        self._client_order_id_validator = client_order_id_validator
        self._on_recording_failure = on_recording_failure
        self._startup_check = startup_check

    def _dispatch_refusal(self, operation: str, args: tuple, reason: str) -> None:
        if operation == SUBMIT_ORDER and len(args) > 1:
            self._refuse((args[1],), reason)
        elif operation == SUBMIT_ORDER_LIST and len(args) > 1:
            orders = tuple(getattr(args[1], "orders", ()))
            if orders:
                self._refuse(orders, reason)
            else:
                self._report(OrderRefusal("", "", "", reason))
        elif operation == MODIFY_ORDER and len(args) > 1:
            self._report(OrderRefusal(str(args[1]), "", "", reason))
        else:
            self._report(OrderRefusal("", "", "", reason))

    @_serialized_dispatch
    def submit_order(
        self,
        submit: Callable[..., None],
        order: Any,
        *args: Any,
        **kwargs: Any,
    ) -> bool:
        refusal = self._pre_trade_refusal(order)
        if refusal is not None:
            self._refuse((order,), refusal)
            return False
        reservations = ()
        try:
            intent = _SubmitIntent(order, args, kwargs)
            reservations = self._boundary.before_submit_order(intent)
            self._boundary.assert_control_current()
            if reservations and self._boundary.has_platform_risk_observation:
                loop = get_running_loop()
                dispatch = partial(
                    self._submit_committed_platform_order, submit, intent, reservations
                )
                self._boundary.defer_platform_order_dispatch(
                    reservations, partial(loop.call_soon, dispatch)
                )
                return True
            if not self._boundary.before_dispatch(reservations):
                self._refuse((order,), "custos_local_close_already_dispatched")
                return False
        except RuntimeRiskPending as exc:
            if reservations:
                self._compensate(
                    lambda: self._boundary.rollback_submit(
                        reservations, command_id=runner_command_id(intent)
                    )
                )
            self._refuse((order,), self._reservation_refusal_reason(exc), exc=exc)
            return False
        except Exception as exc:  # noqa: BLE001 - every refusal reason is reported below
            if reservations and self._boundary.has_platform_risk_observation:
                self._compensate(
                    lambda: self._boundary.rollback_submit(
                        reservations, command_id=runner_command_id(intent)
                    )
                )
            self._refuse((order,), self._reservation_refusal_reason(exc), exc=exc)
            return False
        try:
            answer = submit(order, *intent.dispatch_args, **intent.dispatch_kwargs)
        except Exception:
            self._compensate(
                lambda: self._boundary.dispatch_failed(
                    reservations, command_id=runner_command_id(intent)
                )
            )
            raise
        return self._went(answer, (order,), reservations, intent)

    def _went(self, answer: Any, orders: tuple, reservations: tuple, intent: Any) -> bool:
        """Whether orders let out here were sent, by what the strategy's own submit said.

        NautilusTrader's submit returns None. A strategy that turns an order down itself says
        so with ``False``, and nothing was sent then: the caller must hear it, or it notes as
        sent an order nobody has, and what was reserved is returned. It is no refusal of the
        runner's, so it is logged and not recorded as one."""
        if answer is not False:
            return True
        self._compensate(
            lambda: self._boundary.orders_declined(
                orders, reservations, command_id=runner_command_id(intent)
            )
        )
        _log.warning(
            "runner_order_declined_by_strategy",
            order_count=len(orders),
            client_order_ids=[str(order.client_order_id) for order in orders],
        )
        return False

    def _submit_committed_platform_order(self, submit, intent, reservations) -> None:
        try:
            if not self._boundary.begin_platform_order_dispatch(reservations, intent):
                return
        except Exception as exc:  # no engine dispatch without a committed attempt
            self._refuse((intent.order,), self._reservation_refusal_reason(exc), exc=exc)
            return
        entered_submit = False
        try:
            with self._boundary.dispatch_control():
                self._boundary.arm_committed_platform_order(intent.order, reservations)
                entered_submit = True
                answer = submit(intent.order, *intent.dispatch_args, **intent.dispatch_kwargs)
        except Exception as exc:  # noqa: BLE001 - dispatch may have left the process
            if entered_submit:
                self._boundary.freeze_uncertain_platform_dispatch()
                _log.error("runner_platform_dispatch_uncertain", error_type=type(exc).__name__)
                return
            self._compensate(
                lambda: self._boundary.rollback_submit(
                    reservations, command_id=runner_command_id(intent)
                )
            )
            self._refuse((intent.order,), self._reservation_refusal_reason(exc), exc=exc)
            return
        # The caller was told long ago that the order went; the strategy settles that itself.
        self._went(answer, (intent.order,), reservations, intent)

    @_serialized_dispatch
    def submit_order_list(
        self,
        submit: Callable[..., None],
        order_list: Any,
        *args: Any,
        **kwargs: Any,
    ) -> bool:
        if self._boundary.uses_durable_reductions:
            self._refuse((), "custos_local_order_list_unsupported")
            return False
        orders = tuple(order_list.orders)
        # One unusable leg fails the list: the venue would refuse that leg and leave
        # the rest as an unintended partial structure.
        for order in orders:
            refusal = self._pre_trade_refusal(order)
            if refusal is not None:
                self._refuse(orders, refusal)
                return False
        intent = _SubmitListIntent(order_list)
        try:
            reservations = self._boundary.before_submit_order_list(intent)
            self._boundary.assert_control_current()
        except Exception as exc:  # noqa: BLE001 - every refusal reason is reported below
            self._refuse(orders, self._reservation_refusal_reason(exc), exc=exc)
            return False
        try:
            answer = submit(order_list, *args, **kwargs)
        except Exception:
            self._compensate(
                lambda: self._boundary.rollback_submit(
                    reservations, command_id=runner_command_id(intent)
                )
            )
            raise
        return self._went(answer, orders, reservations, intent)

    @_serialized_dispatch
    def modify_order(
        self,
        modify: Callable[..., None],
        client_order_id: Any,
        quantity: Any = None,
        price: Any = None,
        trigger_price: Any = None,
        *args: Any,
        **kwargs: Any,
    ):
        # 2.0 identifies the order to modify by id, not by handing over the object.
        # This used to read ``.client_order_id`` off the argument, which works only
        # for a double shaped like the old API -- against the real strategy it raised
        # AttributeError before any judgement was made.
        if self._boundary.uses_durable_reductions:
            self._refuse((), "custos_local_order_modification_unsupported")
            return None
        intent = _ModifyIntent(client_order_id, quantity, price, trigger_price)
        try:
            modification = self._boundary.before_modify_order(intent)
            self._boundary.assert_control_current()
        except Exception as exc:  # noqa: BLE001 - every refusal reason is reported below
            # Symmetric with the submit path, which has always reported its refusals;
            # this one used to fall through to a nautilus rejection event and say
            # nothing itself, and there is no such event any more.
            self._refuse_modification(intent, self._reservation_refusal_reason(exc), exc=exc)
            return None
        # Events for the order during the call are what show whether the amendment left;
        # the boundary decides after the call, on success and on failure alike. A
        # failure after the venue saw the amendment is not a reason to give back the
        # larger outcome it may still have.
        self._boundary.begin_modification_call(modification)
        try:
            result = modify(client_order_id, quantity, price, trigger_price, *args, **kwargs)
        except Exception:
            self._compensate(lambda: self._boundary.end_modification_call(modification))
            raise
        self._compensate(lambda: self._boundary.end_modification_call(modification))
        return result

    def _compensate(self, rollback: Callable[[], None]) -> None:
        try:
            rollback()
        except Exception as error:  # noqa: BLE001 - compensation must not replace execution failure
            self._boundary.fallback_breaker.fail_closed("runner_dispatch_compensation_failed")
            _log.error("runner_dispatch_compensation_failed", error_type=type(error).__name__)

    @_serialized_dispatch
    def modify_orders(self, _modify: Callable[..., None], *_args: Any, **_kwargs: Any):
        """Refuse batch modification outright.

        ``modify_orders`` builds its command natively, so the per-order judgement in
        :meth:`modify_order` is never reached -- a frozen breaker would watch a
        resting order's quantity grow. Honouring it properly means reserving every
        leg atomically, which is its own piece of work; until that exists the honest
        answer is no, rather than a judgement that silently applies to nothing.
        """
        self._refuse((), _BATCH_MODIFY_REJECTION_REASON)
        return None

    @_serialized_dispatch
    def market_exit(self, _exit: Callable[..., None], *_args: Any, **_kwargs: Any):
        """Refuse the exit nautilus would perform on the strategy's behalf.

        Everything it submits is built past this gate, so allowing the call would
        put orders on the venue that no reservation covers. Flattening goes through
        the host's shutdown policy, which submits through the ordinary path.
        """
        _log.warning(
            "runner_market_exit_refused",
            reason_code=_MARKET_EXIT_REJECTION_REASON,
        )
        self._report(
            OrderRefusal(
                client_order_id="",
                instrument_id="",
                side="",
                reason_code=_MARKET_EXIT_REJECTION_REASON,
            )
        )
        return None

    @_serialized_dispatch
    def close_position(self, close: Callable[..., None], *args: Any, **kwargs: Any):
        """Let a reduce-only close through; refuse a plain one.

        ``close_position`` is compiled, so the order it builds reaches the venue
        without passing the ``submit_order`` hook -- the judgement that stops a
        plain close from opening the opposite side never runs on it. A reduce-only
        close cannot open anything, so it needs no judgement. A plain one does,
        and the strategy already has a path for that: submit the order, where it
        is measured against the room actually left on the position.
        """
        if self._boundary.uses_durable_reductions:
            return self._refuse_plain_native_close(CLOSE_POSITION)
        if not self._control_allows_action():
            return None
        if self._native_close_reduces(args, kwargs, flag_index=4):
            position = args[0] if args else kwargs.get("position")
            return self._accounted_native_close(
                close, getattr(position, "instrument_id", None), args, kwargs
            )
        return self._refuse_plain_native_close(CLOSE_POSITION)

    @_serialized_dispatch
    def close_all_positions(self, close: Callable[..., None], *args: Any, **kwargs: Any):
        """Same judgement as close_position, for the all-positions form."""
        if self._boundary.uses_durable_reductions:
            return self._refuse_plain_native_close(CLOSE_ALL_POSITIONS)
        if not self._control_allows_action():
            return None
        if self._native_close_reduces(args, kwargs, flag_index=5):
            instrument_id = args[0] if args else kwargs.get("instrument_id")
            return self._accounted_native_close(close, instrument_id, args, kwargs)
        return self._refuse_plain_native_close(CLOSE_ALL_POSITIONS)

    def _accounted_native_close(self, close, instrument_id, args: tuple, kwargs: dict):
        """Let a reduce-only native close out, and see whether the cache now shows it.

        Its order never passes ``submit_order``, so it is counted by the cache alone; if
        the cache cannot show it, the room on that instrument stays unprovable. One that
        would buy back a short a spot account cannot hold does not go out."""
        if instrument_id is not None:
            try:
                self._boundary.refuse_false_spot_buy(instrument_id)
            except Exception as exc:  # noqa: BLE001 - a short that cannot be judged stays
                reason = self._reservation_refusal_reason(exc)
                _log.warning("runner_native_close_refused", reason_code=reason)
                self._report(OrderRefusal("", str(instrument_id), "buy", reason))
                return None
        before = (
            self._boundary.native_close_snapshot(instrument_id)
            if instrument_id is not None
            else None
        )
        try:
            result = close(*args, **kwargs)
        except Exception:
            self._boundary.native_close_unaccounted(instrument_id, "native_close_failed")
            raise
        self._boundary.native_close_returned(instrument_id, before)
        return result

    @staticmethod
    def _native_close_reduces(args: tuple, kwargs: dict, *, flag_index: int) -> bool:
        if len(args) > flag_index:
            if "reduce_only" in kwargs:
                return False
            flag = args[flag_index]
        else:
            flag = kwargs.get("reduce_only")
        # The native API treats None as its true default; truthy values are not proof.
        return flag is None or flag is True

    @_serialized_dispatch
    def cancel(self, cancel: Callable[..., None], *args: Any, **kwargs: Any):
        if not self._control_allows_action():
            return None
        return cancel(*args, **kwargs)

    def _control_allows_action(self) -> bool:
        try:
            self._boundary.assert_control_current()
            return True
        except Exception as exc:  # noqa: BLE001 - unknown authority must never reach execution
            _log.warning("runner_execution_control_refused", error_type=type(exc).__name__)
            self._report(OrderRefusal("", "", "", _CONTROL_REJECTION_REASON))
            return False

    def _refuse_plain_native_close(self, method_name: str):
        _log.warning(
            "runner_native_plain_close_refused",
            method=method_name,
            reason_code=_NATIVE_PLAIN_CLOSE_REJECTION_REASON,
        )
        self._report(
            OrderRefusal(
                client_order_id="",
                instrument_id="",
                side="",
                reason_code=_NATIVE_PLAIN_CLOSE_REJECTION_REASON,
            )
        )
        return None

    def _pre_trade_refusal(self, order: Any) -> str | None:
        """The reasons that can be read off the order alone, before any reservation."""
        if self._client_order_id_validator is not None and not self._client_order_id_validator(
            str(order.client_order_id)
        ):
            return "custos_runner_client_order_id_invalid_for_venue"
        if self._client_order_id_too_long(order):
            return _CLIENT_ORDER_ID_REJECTION_REASON
        if self._would_be_routed_away(order):
            return _ROUTED_AWAY_REJECTION_REASON
        return None

    @staticmethod
    def _would_be_routed_away(order: Any) -> bool:
        """Whether nautilus would hand this order to the emulator or an algorithm.

        Either one resubmits it from inside the engine, where this gate is not, so
        the reservation taken here would stop describing what is actually working.
        """
        return (
            getattr(order, "emulation_trigger", None) is not None
            or getattr(order, "exec_algorithm_id", None) is not None
        )

    def _client_order_id_too_long(self, order: Any) -> bool:
        """Refuse an id the venue will refuse, before it costs a round trip.

        The id's shape is chosen where the strategy config is built, and nothing after
        construction can change it. That makes the config a convention rather than an
        invariant: a signed artifact whose adapter builds its own config, or a strategy
        passing an explicit client_order_id, reaches the venue without ever consulting
        that builder. Both would reproduce the -4015 rejection of every order while
        every test about the builder stayed green.

        The cap comes from the venue module for the connector this deployment trades
        on. A venue that has none measured against it declares ``None``, and this
        refuses nothing there: a cap carried over from another exchange would be a
        claim about a venue nobody has asked.
        """
        if self._client_order_id_len_limit is None:
            return False
        return len(str(order.client_order_id)) >= self._client_order_id_len_limit

    def _refuse_modification(
        self, intent: Any, reason_code: str, *, exc: Exception | None = None
    ) -> None:
        """Report a refused modification, reading the order back from the cache.

        The refusal names an instrument and a side, and with only an id in hand those
        come from what the engine believes is resting -- not from an object the caller
        supplied.
        """
        order = self._cached_order(intent.client_order_id)
        self._refuse(
            (order,) if order is not None else (),
            reason_code,
            exc=exc,
        )
        if order is None:
            _log.warning(
                "runner_modification_refused_for_unknown_order",
                client_order_id=str(intent.client_order_id),
                reason_code=reason_code,
            )

    def _cached_order(self, client_order_id: Any) -> Any:
        try:
            return self._boundary.cached_order(client_order_id)
        except Exception:  # noqa: BLE001 - a refusal must not be lost to its own report
            return None

    def _refuse(self, orders: tuple, reason_code: str, *, exc: Exception | None = None) -> None:
        _log.warning(
            "runner_order_refused",
            reason_code=reason_code,
            order_count=len(orders),
            error_type=type(exc).__name__ if exc is not None else None,
        )
        for order in orders:
            self._report(
                OrderRefusal(
                    client_order_id=str(getattr(order, "client_order_id", "")),
                    instrument_id=str(getattr(order, "instrument_id", "")),
                    side=_order_side(order),
                    reason_code=reason_code,
                )
            )

    def _report(self, refusal: OrderRefusal) -> None:
        if isinstance(self._boundary, RunnerReservationBoundary) and (
            self._boundary.defer_opening_refusal(lambda: self._record_refusal(refusal))
        ):
            return
        self._record_refusal(refusal)

    def _record_refusal(self, refusal: OrderRefusal) -> None:
        if self._on_refusal is None:
            return
        try:
            self._on_refusal(refusal)
        except Exception as exc:  # noqa: BLE001 - a refusal must not be undone by its own reporting
            self._boundary.fallback_breaker.fail_closed("execution_refusal_recording_failed")
            if self._on_recording_failure is not None:
                try:
                    self._on_recording_failure(
                        f"execution_refusal_recording_failed:{type(exc).__name__}"
                    )
                except Exception:  # noqa: BLE001 - the freeze must survive a broken health sink
                    _log.error("runner_order_refusal_health_unreported")
            _log.error(
                "runner_order_refusal_unreported",
                reason_code=refusal.reason_code,
            )

    @staticmethod
    def _reservation_refusal_reason(exc: Exception) -> str:
        if isinstance(exc, OrderGateRefusal):
            return exc.reason_code
        if isinstance(exc, RunnerStateAuthorityError):
            return _POLICY_REJECTION_REASON
        if isinstance(exc, RunnerRiskIncreaseFrozenError):
            return _FALLBACK_BREAKER_REJECTION_REASON
        return _SAFETY_BOUNDARY_REJECTION_REASON


def _order_side(order: Any) -> str:
    raw = str(getattr(order, "side", "") or getattr(order, "order_side", "")).lower()
    return raw.rpartition(".")[2]


def require_no_bypass_config(strategy: Any) -> None:
    """Refuse a strategy configured to let nautilus submit on its behalf.

    With any of these on, the order manager submits contingent or emulated orders
    from inside the engine, which never passes the gate. They default off, so this
    is a check rather than a restriction -- but it is the check that lets the gate's
    coverage be stated at all.
    """
    config = getattr(strategy, "config", None)
    enabled = [switch for switch in BYPASS_CONFIG_SWITCHES if bool(getattr(config, switch, False))]
    if enabled:
        raise StrategyHookUnsupported(
            f"strategy {type(strategy).__name__} enables {', '.join(enabled)}, which lets "
            "nautilus submit orders past the runner's safety gate"
        )


def install_order_gate(strategy: Any, gate: RunnerSafetyOrderGate) -> None:
    """Put the gate in front of every way this strategy can reach the venue."""
    require_no_bypass_config(strategy)
    bind_native_delivery = getattr(strategy, "_bind_control_delivery", None)
    if bind_native_delivery is not None and gate._boundary.platform_opening_gate is not None:
        if not callable(bind_native_delivery):
            raise StrategyHookUnsupported("native control delivery binding is not callable")
        bind_native_delivery(gate._boundary.dispatch_control)
    methods = (
        (SUBMIT_ORDER, gate.submit_order),
        (SUBMIT_ORDER_LIST, gate.submit_order_list),
        (MODIFY_ORDER, gate.modify_order),
        (MODIFY_ORDERS, gate.modify_orders),
        (MARKET_EXIT, gate.market_exit),
        (CLOSE_POSITION, gate.close_position),
        (CLOSE_ALL_POSITIONS, gate.close_all_positions),
        (CANCEL_ORDER, gate.cancel),
        (CANCEL_ORDERS, gate.cancel),
        (CANCEL_ALL_ORDERS, gate.cancel),
    )
    for method_name, decide in methods:
        install_hook(
            strategy,
            method_name,
            lambda original, _decide=decide: (
                lambda *args, **kwargs: _decide(original, *args, **kwargs)
            ),
        )
    _log.info(
        "runner_order_gate_installed",
        strategy=type(strategy).__name__,
        methods=[name for name, _decide in methods],
    )


def install_recorded_order_gate(
    strategy: Any,
    *,
    cache: Any,
    boundary: RunnerReservationBoundary,
    recorder: ExecutionRefusalRecorder | None,
    on_recording_failure: Callable[[str], None],
    client_order_id_len_limit: int | None,
    account_model: str,
    venue: str | None,
    client_order_id_validator: Callable[[str], bool] | None = None,
) -> None:
    """Install the gate with the account model the deployment's connector settles in."""
    if recorder is None:
        raise RuntimeError("runner safety gate requires an execution recorder")
    boundary.bind_runtime(
        semantics=NautilusCachedOrderSemantics(cache, account_model=account_model, venue=venue)
    )

    def record(refusal: OrderRefusal) -> None:
        recorder.record_local_refusal(
            client_order_id=refusal.client_order_id,
            instrument_id=refusal.instrument_id,
            side=refusal.side,
            reason_code=refusal.reason_code,
        )

    install_order_gate(
        strategy,
        RunnerSafetyOrderGate(
            boundary=boundary,
            client_order_id_len_limit=client_order_id_len_limit,
            client_order_id_validator=client_order_id_validator,
            on_refusal=record,
            on_recording_failure=on_recording_failure,
        ),
    )
