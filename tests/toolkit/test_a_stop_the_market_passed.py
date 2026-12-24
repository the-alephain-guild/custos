"""A stop the venue refuses because the market is past its price: what it was for is closed.

The position is long 1 at 100. An ATR stop goes to 96, the ``max_loss_pct`` bound is 95.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace as NS

import pytest

pytest.importorskip("nautilus_trader")

from custos_toolkit.config import ConfigWrapper, deep_merge, load_config  # noqa: E402
from custos_toolkit.risk.exchange_errors import is_stop_passed  # noqa: E402
from custos_toolkit.signals.types import Signal  # noqa: E402
from custos_toolkit_nautilus.adapter.config.risk import build_risk_config  # noqa: E402
from custos_toolkit_nautilus.adapter.coordinators import OrderReconciler  # noqa: E402
from custos_toolkit_nautilus.adapter.orders import _CLOSE_INFLIGHT_TIMEOUT_NS  # noqa: E402
from custos_toolkit_nautilus.adapter.sltp_mode import SLTPMode  # noqa: E402
from nautilus_trader.model import Money, OrderSide, OrderType  # noqa: E402

from tests.toolkit._strategy_harness import Harness  # noqa: E402
from tests.toolkit.test_where_a_lost_stop_goes import _atr  # noqa: E402

D = Decimal
PASSED = "code=-2021, msg=Order would immediately trigger."
_MODES = [SLTPMode.EXCHANGE, SLTPMode.HYBRID]


def _held(mode: SLTPMode = SLTPMode.EXCHANGE, *, account: str = "MARGIN") -> Harness:
    h = Harness(mode=mode)
    h.cache.account_for_venue = lambda _venue: NS(account_type=account)
    h._reconciler = OrderReconciler(h)
    return h


def _repair(h: Harness):
    """The stop the per-bar repair sends now."""
    h.now_ns += 61_000_000_000
    h.ctx.unprotected = None
    h._reconciler.ensure_exchange_sl_protection(h.ctx)
    return h.sent[-1]


def _refuse(h: Harness, order, reason: str = PASSED) -> None:
    order.is_open, order.is_closed = False, True
    h._reconciler.handle_order_rejected(
        NS(instrument_id=h.instrument.id, client_order_id=order.client_order_id, reason=reason)
    )


def _said(h: Harness, what: str) -> bool:
    return any(what in call.args[0] for call in h.log.error.call_args_list)


@pytest.mark.parametrize("mode", _MODES)
def test_the_position_is_closed_once_and_only_reduced(mode) -> None:
    h = _held(mode)
    _refuse(h, _repair(h))
    ((args, how),) = h.closed
    assert args == (h.position,) and how["reduce_only"] is True
    assert not h.ctx.order_tracker.can_submit_close(h.now_ns + _CLOSE_INFLIGHT_TIMEOUT_NS - 1)
    assert _said(h, "stop_passed")


@pytest.mark.parametrize("mode", _MODES)
def test_another_refusal_closes_nothing(mode) -> None:
    h = _held(mode)
    _refuse(h, _repair(h), "code=-1111, msg=Precision is over the maximum.")
    assert h.closed == []


def _beside_another(mode: SLTPMode, *, account: str = "MARGIN") -> tuple[Harness, NS]:
    """A stop that rests for 0.7 of the position."""
    h = _held(mode, account=account)
    other = h.order(
        OrderType.STOP_MARKET,
        order_side=OrderSide.SELL,
        quantity=D("0.7"),
        trigger_price=D("95"),
        reduce_only=account == "MARGIN",
    )
    if mode is SLTPMode.HYBRID:
        h.ctx.order_tracker.add_exchange_sl_order(other.client_order_id, D("0.7"))
    else:
        h.ctx.order_tracker.add_sl_order(other.client_order_id, D("0.7"))
    return h, other


@pytest.mark.parametrize("mode", _MODES)
def test_only_what_no_other_stop_covers_is_closed(mode) -> None:
    h, other = _beside_another(mode)
    _refuse(h, _repair(h))
    part = h.sent[-1]
    assert (part.order_type, part.side, D(str(part.quantity)), part.is_reduce_only) == (
        OrderType.MARKET,
        OrderSide.SELL,
        D("0.3"),
        True,
    )
    assert h.closed == [] and other.is_open
    assert part.client_order_id in h.ctx.order_tracker.close_order_ids
    assert not h.ctx.order_tracker.can_submit_close(h.now_ns)


@pytest.mark.parametrize(("free", "sold"), [("0.2995", "0.299"), ("0", None)])
def test_a_cash_account_sells_no_more_than_is_free(free, sold) -> None:
    h, _ = _beside_another(SLTPMode.EXCHANGE, account="CASH")
    have = ["1"]
    held = lambda currency: Money(float(have[0]), currency)  # noqa: E731
    h.cache.account_for_venue = lambda _venue: NS(
        account_type="CASH", balance_free=held, balance_total=held
    )
    stop = _repair(h)
    have[0] = free
    _refuse(h, stop)
    parts = [o for o in h.sent if o.order_type is OrderType.MARKET]
    assert [(D(str(o.quantity)), o.is_reduce_only) for o in parts] == (
        [] if sold is None else [(D(sold), False)]
    )
    assert h.ctx.order_tracker.can_submit_close(h.now_ns) is (sold is None)


def test_a_part_the_order_gate_refused_is_forgotten() -> None:
    h, _ = _beside_another(SLTPMode.EXCHANGE)
    stop = _repair(h)
    h.submit_order = lambda order: h.sent.append(order) or False
    _refuse(h, stop)
    assert h.sent[-1].order_type is OrderType.MARKET
    assert h.ctx.order_tracker.close_order_ids == []
    assert h.ctx.order_tracker.can_submit_close(h.now_ns)


def test_a_refused_close_is_followed_by_the_next_stop_and_the_next_close() -> None:
    h = _held()
    for closes in (1, 2):
        _refuse(h, _repair(h))
        assert len(h.closed) == closes


def test_while_a_close_is_on_its_way_no_other_is_sent() -> None:
    h = _held()
    stop = _repair(h)
    h.ctx.order_tracker.mark_closing(h.now_ns, 1)
    _refuse(h, stop)
    assert h.closed == []


def test_a_shutdown_is_the_runners_to_carry_out() -> None:
    h = _held()
    stop = _repair(h)
    h._shutdown_position_policy = "preserve"
    _refuse(h, stop)
    assert h.closed == []


def test_a_trailing_stop_past_its_activation_price_is_a_gain() -> None:
    h = _held(SLTPMode.NATIVE_TRAILING)
    order = h.order(OrderType.TRAILING_STOP_MARKET, order_side=OrderSide.SELL, quantity=D("1"))
    h.ctx.order_tracker.add_exchange_sl_order(order.client_order_id, D("1"))
    _refuse(h, order)
    assert h.closed == []


@pytest.mark.parametrize("mode", _MODES)
def test_switched_off_it_closes_nothing_and_says_so(mode) -> None:
    h = _held(mode)
    h.config.risk.trade.stop_loss.close_if_passed = False
    _refuse(h, _repair(h))
    assert h.closed == []
    assert _said(h, "stop_passed_not_closed")


@pytest.mark.parametrize("written", [True, False])
@pytest.mark.parametrize("where", ["no atr", "held to the bound", "hybrid", "taken up"])
def test_a_stop_at_a_bound_nobody_wrote_down_closes_nothing(where, written) -> None:
    h = _held(SLTPMode.HYBRID if where == "hybrid" else SLTPMode.EXCHANGE)
    h.config.risk.trade.max_loss_pct_written = written
    if where == "taken up":
        rested = h.order(
            OrderType.STOP_MARKET,
            order_side=OrderSide.SELL,
            quantity=D("1"),
            trigger_price=D("95"),
            reduce_only=True,
        )
        h._reconciler.recover_from_existing_positions()
        rested.is_open, rested.is_closed = False, True
        h.position.avg_px_open = D("110")  # the price stays, the bound moves
    elif where != "hybrid":
        _atr(h, None if where == "no atr" else "9")
    _refuse(h, _repair(h))
    assert len(h.closed) == written
    assert _said(h, "nobody wrote down") is not written


def test_a_stop_with_a_price_of_its_own_does_not_ask_who_wrote_the_bound() -> None:
    h = _held()
    h.config.risk.trade.max_loss_pct_written = False
    _refuse(h, _repair(h))
    assert len(h.closed) == 1


def test_an_entry_whose_stop_was_passed_before_it_arrived_is_closed_again() -> None:
    h = _held()
    h._sltp_coordinator.submit_stop_loss(h.ctx, Signal.enter_long(price=100.0), atr=D("2"))
    _refuse(h, h.sent[-1])
    assert len(h.closed) == 1


@pytest.mark.parametrize(
    ("reason", "passed"),
    [
        (PASSED, True),
        ("ORDER WOULD IMMEDIATELY TRIGGER.", True),
        ("SELL STOP_MARKET order stop px of 96.00 was in the market: bid=95.10", True),
        ("code=-20210", False),
        ("code=-2022, msg=ReduceOnly Order is rejected.", False),
        ("BUY LIMIT order limit px of 96.00 was in the market", False),
        ("", False),
        (None, False),
    ],
)
def test_only_these_words_mean_that_the_price_was_passed(reason, passed) -> None:
    assert is_stop_passed(reason) is passed


def _risk(wrapper: ConfigWrapper):
    return build_risk_config(wrapper.risk, wrapper.raw["risk"]).trade  # type: ignore[index]


def test_a_default_is_told_from_the_same_number_written_down(tmp_path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("strategy:\n  name: s\n", encoding="utf-8")
    default = load_config(path)
    assert (_risk(default).max_loss_pct, _risk(default).max_loss_pct_written) == (0.02, False)
    path.write_text(
        "strategy:\n  name: s\nrisk:\n  trade:\n    max_loss_pct:\n      value: 0.02\n",
        encoding="utf-8",
    )
    written = load_config(path)
    assert (_risk(written).max_loss_pct, _risk(written).max_loss_pct_written) == (0.02, True)
    # What a packaged strategy does: the deployment's own values go over the merged ones.
    for value in ({"value": 0.02}, 0.02):
        over = deep_merge(default.raw, {"risk": {"trade": {"max_loss_pct": value}}})
        assert _risk(ConfigWrapper(over)).max_loss_pct_written is True
    for nothing in ({}, {"risk": {"trade": {"max_loss_pct": {"title": "The most to lose"}}}}):
        assert _risk(ConfigWrapper(deep_merge(default.raw, nothing))).max_loss_pct_written is False
    assert build_risk_config({"trade": {"max_loss_pct": 0.02}}).trade.max_loss_pct_written is True


def test_the_switch_is_read_from_the_configuration(tmp_path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("strategy:\n  name: s\n", encoding="utf-8")
    assert _risk(load_config(path)).stop_loss.close_if_passed is True
    path.write_text(
        "strategy:\n  name: s\nrisk:\n  trade:\n    stop_loss:\n      close_if_passed:\n"
        "        value: false\n",
        encoding="utf-8",
    )
    assert _risk(load_config(path)).stop_loss.close_if_passed is False
