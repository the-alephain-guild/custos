"""An order the gate let out and the strategy's own submit then turned down.

A toolkit strategy answers ``False`` from its own ``submit_order`` for an order it will not
send: one for a quarantined instrument, a close that would do more than close, a stop its
slot has forgotten. The gate sits in front of that call and had said the order went. What is
asserted is what the caller is told and what the boundary still holds for the order.
"""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from decimal import Decimal
from types import SimpleNamespace

import pytest

pytest.importorskip("nautilus_trader")

from structlog.testing import capture_logs  # noqa: E402

from custos.engines.nautilus.runner_safety import (  # noqa: E402
    OrderRefusal,
    install_order_gate,
)
from tests.engines.nautilus.test_runner_safety_execution_boundary import (  # noqa: E402
    DEPLOYMENT_INSTANCE_ID,
    _boundary,
    _gate,
    _GatedStrategy,
    _long_boundary,
    _long_cache,
    _order,
    _plain_sell,
    _Store,
)


class _Declines(_GatedStrategy):
    """Turns down every order named in ``declined``, as a toolkit strategy does."""

    declined: frozenset[str] = frozenset()

    def submit_order(self, order, *_args, **_kwargs):
        if order.client_order_id in self.declined:
            return False
        return super().submit_order(order)

    def submit_order_list(self, order_list, *_args, **_kwargs):
        if any(order.client_order_id in self.declined for order in order_list.orders):
            return False
        return super().submit_order_list(order_list)


def _gated(boundary, *declined: str) -> tuple[_Declines, list[OrderRefusal]]:
    strategy, refusals = _Declines(), []
    strategy.declined = frozenset(declined)
    install_order_gate(strategy, _gate(boundary, refusals, client_order_id_len_limit=None))
    return strategy, refusals


def _released(store: _Store) -> list[str]:
    return [entry[1]["client_order_id"] for entry in store.log if entry[0] == "release"]


def test_an_order_turned_down_is_answered_as_refused_and_its_reservation_returned() -> None:
    store = _Store([])
    strategy, refusals = _gated(_boundary(store), "entry")
    with capture_logs() as events:
        assert strategy.submit_order(_order("entry")) is False
    assert strategy.submitted == []
    assert _released(store) == ["entry"]
    assert store.log[-1][1]["runtime_id"] == DEPLOYMENT_INSTANCE_ID
    assert store.log[-1][1]["reason"] == "rejected"
    (said,) = [e for e in events if e["event"] == "runner_order_declined_by_strategy"]
    assert (said["order_count"], said["log_level"]) == (1, "warning")
    assert refusals == [], "the runner refused nothing"


@pytest.mark.parametrize("answer", [None, True, 0, "", []])
def test_any_other_answer_says_nothing_about_the_order(answer) -> None:
    """NautilusTrader's own submit returns None, and nothing is promised of the rest."""
    store = _Store([])
    seen: list = []

    class _Answers(_GatedStrategy):
        def submit_order(self, order, *_args, **_kwargs):
            seen.append(order)
            return answer

    strategy = _Answers()
    install_order_gate(strategy, _gate(_boundary(store), client_order_id_len_limit=None))
    assert strategy.submit_order(_order("entry")) is True
    assert len(seen) == 1 and _released(store) == []


def test_a_close_turned_down_gives_back_the_room_it_claimed() -> None:
    """Else the next close of the same position would be measured against none left."""
    store = _Store([])
    boundary = _long_boundary(_long_cache("1"), store)
    strategy, _ = _gated(boundary, "first")
    assert strategy.submit_order(_plain_sell("first", quantity="1")) is False
    assert boundary.judged_risk_reducing("first") is None
    assert strategy.submit_order(_plain_sell("second", quantity="1")) is True
    assert boundary.judged_risk_reducing("second") is True
    assert store.log == [], "a reduction reserves nothing"


def test_a_close_that_went_keeps_its_room() -> None:
    boundary = _long_boundary(_long_cache("1"), _Store([]))
    strategy, _ = _gated(boundary)
    assert strategy.submit_order(_plain_sell("first", quantity="1")) is True
    assert strategy.submit_order(_plain_sell("second", quantity="1")) is True
    assert boundary.judged_risk_reducing("second") is False, "it is new risk by then"


def test_a_list_turned_down_returns_what_every_leg_took() -> None:
    store = _Store([])
    boundary = _boundary(store)
    strategy, refusals = _gated(boundary, "stop")
    legs = SimpleNamespace(
        orders=[_order("entry"), _order("add"), _order("stop", reduce_only=True)]
    )
    assert strategy.submit_order_list(legs) is False
    assert strategy.submitted == [] and refusals == []
    assert set(_released(store)) == {"entry", "add"}
    assert boundary.judged_risk_reducing("stop") is None


def test_a_reservation_that_cannot_be_returned_freezes_new_risk() -> None:
    """The caller is told all the same; what the store then holds is not known."""
    store = _Store([])
    boundary = _boundary(store)
    strategy, _ = _gated(boundary, "entry")

    def unavailable(**_kwargs):
        raise OSError("the store cannot be written")

    store.release_order_reservation_sync = unavailable
    assert strategy.submit_order(_order("entry")) is False
    assert not boundary.fallback_breaker.allows_new_orders()


def test_a_durable_claim_is_not_taken_back_on_the_strategys_word() -> None:
    """Only the venue's journal shows that nothing was sent; until then it counts."""
    store, unknown = _Store([]), []
    boundary = _boundary(store)
    boundary._durable_reductions = SimpleNamespace(dispatch_failed=unknown.append)
    held = (SimpleNamespace(client_order_id="close"),)
    boundary.orders_declined((_order("close"),), held, command_id="command")
    assert unknown == ["close"] and _released(store) == []


# ---- an order sent on only later -------------------------------------------------------------


class _Deferring:
    """A boundary that holds a reserved order back until its reservation is committed."""

    has_platform_risk_observation = True
    uses_durable_reductions = False
    platform_opening_gate = None

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.fallback_breaker = SimpleNamespace(
            fail_closed=lambda reason: self.calls.append(("frozen", reason))
        )

    def dispatch_control(self):
        return nullcontext()

    def assert_opening_released(self) -> None: ...

    def require_order_verdict(self) -> None: ...

    def assert_control_current(self) -> None: ...

    def before_submit_order(self, intent):
        return (SimpleNamespace(client_order_id=intent.order.client_order_id),)

    def defer_platform_order_dispatch(self, _reservations, dispatch) -> None:
        dispatch()

    def begin_platform_order_dispatch(self, _reservations, _intent) -> bool:
        return True

    def arm_committed_platform_order(self, order, _reservations) -> None:
        self.calls.append(("armed", order.client_order_id))

    def freeze_uncertain_platform_dispatch(self) -> None:
        self.calls.append(("uncertain",))

    def orders_declined(self, orders, reservations, *, command_id) -> None:
        self.calls.append(
            (
                "returned",
                [order.client_order_id for order in orders],
                [item.client_order_id for item in reservations],
            )
        )
        assert command_id is not None


@pytest.mark.parametrize("declined", [True, False])
async def test_an_order_turned_down_when_it_is_sent_on_returns_its_reservation(declined) -> None:
    """The strategy was told that it went and finds out by itself; the reservation is the
    runner's to return."""
    boundary = _Deferring()
    strategy, refusals = _gated(boundary, *(["entry"] if declined else []))
    order = _order("entry", quantity=str(Decimal("1")))
    assert strategy.submit_order(order) is True
    await asyncio.sleep(0)
    assert boundary.calls == [
        ("armed", "entry"),
        *([("returned", ["entry"], ["entry"])] if declined else []),
    ]
    assert strategy.submitted == ([] if declined else [order])
    assert refusals == []
