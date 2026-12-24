"""What the runner says of entries now, asked before a stop or a position is given up for one."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import MagicMock

import pytest

pytest.importorskip("nautilus_trader")

from custos_toolkit_nautilus.adapter.coordinators import SignalExecutionCoordinator
from custos_toolkit_nautilus.adapter.sltp_mode import SLTPMode
from custos_toolkit_nautilus.adapter.strategy_core import NautilusStrategyCore

from tests.toolkit._strategy_harness import Harness
from tests.toolkit.test_protective_slots_on_engine import _enter, _exit
from tests.toolkit.test_reversal_closes_first import _MODES, _enter_short, _run

D = Decimal
_UNREADABLE = ("entry_admission_unreadable",)


def _raises() -> tuple[str, ...]:
    raise RuntimeError("no")


# What the runner may answer, and what the strategy makes of it.
_ANSWERS = {
    "admitted": (lambda: (), ()),
    "one": (lambda: ("breaker_frozen",), ("breaker_frozen",)),
    "unknown reason": (lambda: ("something_new",), ("something_new",)),
    "raises": (_raises, _UNREADABLE),
    "none": (lambda: None, _UNREADABLE),
    # The earlier form of the question answered True for yes.
    "a yes": (lambda: True, _UNREADABLE),
    "text": (lambda: "breaker_frozen", _UNREADABLE),
    "list": (lambda: [], _UNREADABLE),
    "not reasons": (lambda: (1,), _UNREADABLE),
}


def _asked(ask, *, held: bool = False) -> NS:
    s = NS(new_exposure_held=held, _ask_entry_admission=None, _log_warning=MagicMock())
    if ask is not None:
        NautilusStrategyCore.declare_entry_admission(s, ask)
    return s


@pytest.mark.parametrize("case", _ANSWERS)
@pytest.mark.parametrize("held", [False, True])
def test_the_answer(case, held) -> None:
    ask, reasons = _ANSWERS[case]
    s = _asked(ask, held=held)
    wanted = ("new_exposure_held", *reasons) if held else reasons
    assert NautilusStrategyCore.entry_refusals(s) == wanted
    assert s._log_warning.called is (reasons == _UNREADABLE)


def test_a_runner_without_the_question() -> None:
    assert NautilusStrategyCore.entry_refusals(_asked(None)) == ()
    assert NautilusStrategyCore.entry_refusals(_asked(None, held=True)) == ("new_exposure_held",)


def test_a_reason_is_given_once() -> None:
    s = _asked(lambda: ("reduce_only", "new_exposure_held"), held=True)
    assert NautilusStrategyCore.entry_refusals(s) == ("new_exposure_held", "reduce_only")


def test_only_a_question_can_be_declared() -> None:
    with pytest.raises(TypeError, match="callable, got tuple"):
        NautilusStrategyCore.declare_entry_admission(_asked(None), ())


@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize("case", ["one", "raises"])
def test_nothing_is_given_up_for_an_entry_that_would_be_refused(tmp_path, mode, case) -> None:
    """A reversal leaves the old position with its stop; an entry is not sent. It is asked
    anew each time: once the runner admits them again, the reversal goes ahead."""
    answer = {"now": _ANSWERS["admitted"][0]}
    covered = []

    def closed_to(signal):
        def then(s, ctx, bar):
            if s._ask_entry_admission is None:
                s.declare_entry_admission(lambda: answer["now"]())
            answer["now"] = _ANSWERS[case][0]
            covered.append(s.covered())
            return signal(s, ctx, bar)

        return then

    def opened(s, ctx, bar):
        covered.append(s.covered())
        answer["now"] = _ANSWERS["admitted"][0]
        return _enter_short("600")(s, ctx, bar)

    script = {0: _enter("600"), 2: closed_to(_enter_short("600")), 4: opened}
    fills, _, _ = _run(tmp_path, mode, script)
    rests = D("0" if mode == "tick" else "6")
    assert covered == [(D("6"), rests), (D("6"), rests)]
    assert fills[:3] == [("entry", D("6")), ("close", D("0")), ("entry", D("-6"))]


@pytest.mark.parametrize("mode", _MODES)
@pytest.mark.parametrize("case", ["one", "raises"])
def test_an_exit_asks_nothing(tmp_path, mode, case) -> None:
    asked = []

    def ask():
        asked.append(True)
        return _ANSWERS[case][0]()

    def leave(s, ctx, bar):
        s.declare_entry_admission(ask)
        return _exit()(s, ctx, bar)

    fills, _, strategy = _run(tmp_path, mode, {0: _enter("600"), 2: leave, 4: _enter("600")})
    assert fills == [("entry", D("6")), ("close", D("0"))]
    assert len(asked) == 1, "the entry on bar 4"


@pytest.mark.parametrize(("account", "moves"), [("CASH", False), ("MARGIN", True), (None, False)])
def test_break_even_keeps_the_stop_where_the_new_one_would_be_refused(account, moves) -> None:
    h = Harness(mode=SLTPMode.EXCHANGE)
    h.cache.account_for_venue = lambda _venue: account and NS(account_type=account)
    h.config.risk.trade.stop_loss = NS(break_even=NS(enabled=True, activation_pct=D("0.01")))
    h._risk_manager.should_move_to_break_even.return_value = True
    h._ask_entry_admission = lambda: ("breaker_frozen",)
    move = h._sltp_coordinator.move_stop_to_break_even = MagicMock()
    manage = SignalExecutionCoordinator(h).manage_positions_for_pair
    manage(h.ctx, NS(close=D("105")))
    assert move.called is moves
    h._ask_entry_admission = lambda: ()
    move.reset_mock()
    manage(h.ctx, NS(close=D("105")))
    assert move.called
