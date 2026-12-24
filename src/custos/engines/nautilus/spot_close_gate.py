"""What a run without a reservation gate still has to know of a spot account.

The offline lane books no reservations, so it has no order gate. What can be judged without
one is judged here: a spot account cannot be short, so a close of a short the engine shows
buys what nobody owes and does not go out. Everything else passes as it came.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from decimal import Decimal
from typing import Any

from custos.core.log import get_logger
from custos.core.order_reservation_boundary import FALSE_SPOT_SHORT_REFUSAL
from custos.engines.nautilus.runner_safety import (
    CLOSE_ALL_POSITIONS,
    CLOSE_POSITION,
    MARKET_EXIT,
    SUBMIT_ORDER,
    SUBMIT_ORDER_LIST,
    NautilusCachedOrderSemantics,
    _order_side,
)
from custos.engines.nautilus.strategy_hooks import install_hook

_log = get_logger("custos.spot-close-gate")

BoughtQuantities = Callable[[], Mapping[str, Decimal]]


class SpotAccountView:
    """The same questions the host asks a reservation boundary about a spot account."""

    def __init__(
        self, semantics: NautilusCachedOrderSemantics, bought: BoughtQuantities | None
    ) -> None:
        self._semantics = semantics
        self._bought = bought

    def is_spot(self) -> bool:
        return self._semantics.is_spot()

    def false_spot_short(self, instrument_id: Any) -> bool:
        return self._semantics.false_spot_short(instrument_id)

    def bought_quantities(self) -> Mapping[str, Decimal]:
        """What the deployment bought and was not seen to sell. Nothing where nobody kept
        it: the account's coins are then not taken for the deployment's."""
        return {} if self._bought is None else self._bought()


def install_spot_close_gate(strategy: Any, view: SpotAccountView, cache: Any) -> None:
    """Stand in front of every call of this strategy that could close a position by a buy."""

    def shut(instrument_id: Any) -> bool:
        try:
            closes_nothing = view.false_spot_short(instrument_id)
        except Exception as exc:  # noqa: BLE001 - a short that cannot be judged stays
            _log.error(
                "spot_close_unjudged",
                instrument_id=str(instrument_id),
                error_type=type(exc).__name__,
            )
            closes_nothing = True
        if closes_nothing:
            _log.error(
                "spot_close_refused",
                instrument_id=str(instrument_id),
                reason_code=FALSE_SPOT_SHORT_REFUSAL,
            )
        return closes_nothing

    def buys_back(order: Any) -> bool:
        return (
            bool(order.is_reduce_only)
            and _order_side(order) != "sell"
            and shut(order.instrument_id)
        )

    def order(original: Callable[..., Any]) -> Callable[..., Any]:
        def send(*args: Any, **kwargs: Any) -> Any:
            named = args[0] if args else kwargs["order"]
            return None if buys_back(named) else original(*args, **kwargs)

        return send

    def order_list(original: Callable[..., Any]) -> Callable[..., Any]:
        def send(*args: Any, **kwargs: Any) -> Any:
            named = args[0] if args else kwargs["order_list"]
            legs = getattr(named, "orders", named)
            return None if any(buys_back(leg) for leg in legs) else original(*args, **kwargs)

        return send

    def close(original: Callable[..., Any]) -> Callable[..., Any]:
        def send(*args: Any, **kwargs: Any) -> Any:
            position = args[0] if args else kwargs["position"]
            return None if shut(position.instrument_id) else original(*args, **kwargs)

        return send

    def close_all(original: Callable[..., Any]) -> Callable[..., Any]:
        def send(*args: Any, **kwargs: Any) -> Any:
            instrument_id = args[0] if args else kwargs["instrument_id"]
            return None if shut(instrument_id) else original(*args, **kwargs)

        return send

    def exit_market(original: Callable[..., Any]) -> Callable[..., Any]:
        def send(*args: Any, **kwargs: Any) -> Any:
            held = {position.instrument_id for position in cache.positions_open()}
            if any([shut(instrument_id) for instrument_id in held]):
                return None
            return original(*args, **kwargs)

        return send

    for name, guard in (
        (SUBMIT_ORDER, order),
        (SUBMIT_ORDER_LIST, order_list),
        (CLOSE_POSITION, close),
        (CLOSE_ALL_POSITIONS, close_all),
        (MARKET_EXIT, exit_market),
    ):
        if callable(getattr(strategy, name, None)):  # What it cannot call buys nothing.
            install_hook(strategy, name, guard)


__all__ = ["BoughtQuantities", "SpotAccountView", "install_spot_close_gate"]
