"""The sales and stops of a spot release go through the runner's real order gate.

A cash account's stop is a plain sale, and the gate counts it against the position until it
has heard that the stop is gone. It hears that in ``on_order_event``, which NautilusTrader
calls after ``on_order_canceled``: a sale sent from the latter finds no room and is refused.
Here the gate, its reservation store and the forwarding of events are the runner's own, the
strategy is the toolkit's, and the venue is simulated.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

pytest.importorskip("nautilus_trader")
pytest.importorskip("custos_toolkit_nautilus")

from custos.core.execution_reservation_store import PlatformReservationStore  # noqa: E402
from custos.core.fallback_breaker import FallbackBreaker, FallbackBreakerConfig  # noqa: E402
from custos.core.order_reservation_boundary import RunnerReservationBoundary  # noqa: E402
from custos.engines.nautilus.runner_safety import (  # noqa: E402
    NautilusCachedOrderSemantics,
    RunnerSafetyOrderGate,
    install_order_gate,
)
from custos.engines.nautilus.strategy_event_forwarding import (  # noqa: E402
    StrategyEventForwarder,
)
from tests.test_order_reservation import INSTANCE_A, POLICY_ID, _store  # noqa: E402
from tests.toolkit.test_spot_release_on_engine import (  # noqa: E402
    _STOP_AT,
    _contain,
    _emergency,
    _enter,
    _exit,
    _run,
)

_HELD = Decimal("0.001")


def _behind_the_gate(tmp_path, refusals: list, breaker: FallbackBreaker):
    store = _store(tmp_path / "state.sqlite")

    def install(engine, strategy) -> None:
        boundary = RunnerReservationBoundary(
            store=PlatformReservationStore(store, deployment_instance_id=INSTANCE_A),
            runtime_id=INSTANCE_A,
            policy_id=POLICY_ID,
            fallback_breaker=breaker,
            trading_mode="sandbox",
            semantics=NautilusCachedOrderSemantics(
                engine.cache, account_model="spot", venue="BINANCE"
            ),
        )
        forwarder = StrategyEventForwarder(
            deployment_instance_id=str(INSTANCE_A), on_sink_failure=lambda *a: refusals.append(a)
        )
        boundary.bootstrap(forwarder)
        forwarder.install(strategy)
        gate = RunnerSafetyOrderGate(
            boundary=boundary, client_order_id_len_limit=None, on_refusal=refusals.append
        )
        install_order_gate(strategy, gate)

    return install


@pytest.mark.parametrize("frozen", [False, True])
@pytest.mark.parametrize("latency_ms", [0, 100])
@pytest.mark.parametrize("way", ["exit", "partial", "contain", "emergency"])
@pytest.mark.parametrize("mode", ["hybrid", "exchange"])
def test_the_gate_refuses_none_of_it(tmp_path, mode, way, latency_ms, frozen) -> None:
    """Also with the breaker tripped: then only what reduces gets out."""
    refusals: list = []
    breaker = FallbackBreaker(
        FallbackBreakerConfig(max_drawdown_pct=Decimal("10"), max_notional=Decimal("150"))
    )
    act = {"exit": _exit(), "partial": _exit("30"), "contain": _contain, "emergency": _emergency}

    def leave(s, ctx, bar):
        if frozen:
            breaker.fail_closed("tripped by the test")
        return act[way](s, ctx, bar)

    ran = _run(
        tmp_path,
        mode,
        {0: _enter("80"), 2: leave},
        latency_ms=latency_ms,
        prepare=_behind_the_gate(tmp_path, refusals, breaker),
    )
    sold = Decimal("0.000375") if way == "partial" else _HELD
    assert refusals == []
    assert (ran.sold, ran.held) == ([sold], _HELD - sold)
    assert ran.rested[-1] == ([(_STOP_AT[mode], _HELD - sold)] if way == "partial" else [])
