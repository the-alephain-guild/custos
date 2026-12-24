"""A spot account may hold coins that no position of the engine explains.

After a restart the engine does not know the coins the account has, and once they are sold it
shows a short. What says whether anything is held is the balance. So no stop that sells is
withdrawn there, no short is bought back, nothing is called clear or kept that is not, and a
person is asked for.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace

import pytest
from structlog.testing import capture_logs

from custos.core.engine_protocol import EngineStopUnprotected
from custos.engines.nautilus import host as nautilus_host
from custos.engines.nautilus.host import NtTradingNodeHost
from tests.fixtures.fake_live_node import FakeLiveNodeType
from tests.test_nt_trading_node_host import (
    _Artifact,
    _credential,
    _ShutdownAwareStrategy,
    _spec,
    _VenueOrder,
    _VenuePosition,
)
from tests.test_portfolio_dust import (
    SODEX_VBTC,
    VBTC,
    _Account,
    _DustyCache,
    _Position,
    _Runtime,
)
from tests.test_reservation_fill_identity import INSTANCE_A
from tests.test_reservation_fill_identity import _boundary as _reservation_boundary

_PAIR = "BTCUSDT-PERP.BINANCE"
_OTHER = "ETHUSDT-PERP.BINANCE"
_BOUGHT = {_PAIR: Decimal("0.3")}


class _Boundary:
    """The order gate's boundary of a spot account: any short is one it cannot hold."""

    platform_opening_gate = None

    def __init__(self, cache) -> None:
        self._cache = cache
        self.unreadable = False
        self.spot = True

    def is_spot(self) -> bool:
        return self.spot

    def bought_quantities(self):
        return _BOUGHT

    def false_spot_short(self, instrument_id) -> bool:
        if self.unreadable:
            raise RuntimeError("cache is unreadable")
        return any(item.is_short for item in self._cache.positions_open(instrument_id))


class _Logs:
    def __init__(self) -> None:
        self.facts: list[dict] = []
        self.fails = 0

    def emit_sync(self, _authority, **event) -> None:
        if self.fails:
            self.fails -= 1
            raise RuntimeError("no fact stream")
        self.facts.append(event)


def _short(**changes) -> _VenuePosition:
    return _VenuePosition(is_long=False, is_short=True, **changes)


class _Order(_VenueOrder):
    order_type = "OrderType.STOP_MARKET"


def _order(client_order_id: str, side: str, **changes) -> _VenueOrder:
    return _Order(
        **{"is_reduce_only": False, **changes},
        client_order_id=client_order_id,
        side=f"OrderSide.{side}",
    )


async def _deployed(
    monkeypatch, *, policy: str = "preserve", by_position: bool = True, offline: bool = False
):
    monkeypatch.setattr(nautilus_host, "LiveNode", FakeLiveNodeType)
    host = NtTradingNodeHost()
    host._shutdown_poll_secs = 0.01  # noqa: SLF001 - fixture wiring
    host._shutdown_stable_polls = 1  # noqa: SLF001 - fixture wiring
    host._containment_confirm_secs = 0.2  # noqa: SLF001 - fixture wiring
    host._containment_retry_secs = 0  # noqa: SLF001 - fixture wiring
    host._loose_coins_settle_secs = 0.05  # noqa: SLF001 - fixture wiring
    strategy = _ShutdownAwareStrategy()
    if by_position:
        strategy.false_spot_shorts = lambda: ()
    spec = _spec(
        "false-spot-short",
        trading_mode="testnet",
        shutdown_policy={
            "schema_version": 1,
            "position_policy": policy,
            "confirmation_timeout_secs": 1,
        },
    )
    await host.deploy(spec, _credential(), _Artifact(strategy=strategy))
    instance = spec["deployment_instance_id"]
    strategy.node = host._active_nodes[instance].node  # noqa: SLF001 - fixture wiring
    cache = strategy.node.cache
    boundary = _Boundary(cache)
    # A run without reservations has something else to ask the same questions.
    judges = host._spot_views if offline else host._runner_safety_boundaries  # noqa: SLF001
    judges[instance] = boundary
    coins: dict = {}

    def read(_runtime, bought):
        assert bought is _BOUGHT
        if "unread" in coins:
            raise ValueError("no account")
        return dict(coins)

    monkeypatch.setattr(
        host._portfolio_snapshot_provider,  # noqa: SLF001 - fixture wiring
        "coins_without_position",
        read,
        raising=True,
    )
    logs = _Logs()
    host._runtime_logs = logs  # noqa: SLF001 - fixture wiring
    host._runner_fact_contexts[instance] = (  # noqa: SLF001 - fixture wiring
        SimpleNamespace(authority=SimpleNamespace(stream_key="stream")),
    )
    return SimpleNamespace(
        host=host,
        strategy=strategy,
        instance=instance,
        cache=cache,
        boundary=boundary,
        logs=logs,
        coins=coins,
    )


def _names(events) -> list[str]:
    return [event["event"] for event in events]


def _resting(run) -> list[str]:
    return [order.client_order_id for order in run.cache.orders]


# ---- containment -------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("by_position", [True, False])
async def test_containment_keeps_the_stop_of_coins_it_does_not_know(monkeypatch, by_position):
    run = await _deployed(monkeypatch, by_position=by_position)
    run.coins[_PAIR] = Decimal("0.3")
    run.cache.orders.extend([_order("O-stop", "SELL"), _order("O-entry", "BUY")])

    with capture_logs() as events:
        for _ in range(3):
            await run.host.flatten_positions(run.instance, "drawdown_breach")

    assert _resting(run) == ["O-stop"] and run.strategy.cancelled == ["O-entry"]
    assert run.strategy.closed == []
    names = _names(events)
    assert names.count("nt_spot_holding_needs_person") == 1, "said once, not at every look"
    assert not {"nt_containment_confirmed", "nt_containment_still_clear"} & set(names)
    (fact,) = run.logs.facts
    assert (fact["level"], fact["component"], fact["message"], fact["structured_fields"]) == (
        "ERROR",
        "custos.portfolio",
        "spot_holding_needs_person",
        {"instrument_id": _PAIR, "action": "needs_person", "quantity": "0.3"},
    )


@pytest.mark.asyncio
async def test_containment_with_nothing_but_unknown_coins_asks_for_a_person(monkeypatch) -> None:
    """No position and no order: the engine's own view is empty, the account is not."""
    run = await _deployed(monkeypatch)
    run.host._containment_confirmed.add(run.instance)  # noqa: SLF001 - it was clear before
    run.coins[_PAIR] = Decimal("0.3")

    with capture_logs() as events:
        await run.host.flatten_positions(run.instance, "drawdown_breach")

    names = [name for name in _names(events) if "stops" not in name]
    assert names == ["nt_spot_holding_needs_person"]


@pytest.mark.asyncio
async def test_a_balance_that_follows_its_fill_is_waited_for(monkeypatch) -> None:
    run = await _deployed(monkeypatch)
    run.host._loose_coins_settle_secs = 5  # noqa: SLF001 - fixture wiring
    run.cache.positions.append(_VenuePosition())

    def close(_instrument_id: str) -> None:
        run.cache.positions.clear()
        run.coins[_PAIR] = Decimal("1")
        asyncio.get_running_loop().call_later(0.05, run.coins.clear)

    run.strategy.close_all_positions_with_fallback = close

    with capture_logs() as events:
        await run.host.flatten_positions(run.instance, "drawdown_breach")

    assert "nt_containment_confirmed" in _names(events) and run.logs.facts == []


@pytest.mark.asyncio
async def test_a_stop_waits_for_a_balance_that_follows_its_fill(monkeypatch) -> None:
    run = await _deployed(monkeypatch, policy="flatten")
    run.host._loose_coins_settle_secs = 5  # noqa: SLF001 - fixture wiring
    run.coins[_PAIR] = Decimal("0.3")
    asyncio.get_running_loop().call_later(0.05, run.coins.clear)

    with capture_logs() as events:
        await run.host.stop(run.instance)

    assert "nt_shutdown_flatten_confirmed" in _names(events) and run.logs.facts == []


@pytest.mark.asyncio
async def test_what_was_said_is_not_waited_for_again(monkeypatch) -> None:
    run = await _deployed(monkeypatch)
    run.coins[_PAIR] = Decimal("0.3")
    await run.host.flatten_positions(run.instance, "drawdown_breach")
    run.host._loose_coins_settle_secs = 60  # noqa: SLF001 - fixture wiring

    await asyncio.wait_for(run.host.flatten_positions(run.instance, "drawdown_breach"), 2)


@pytest.mark.asyncio
async def test_a_balance_that_cannot_be_read_is_not_empty(monkeypatch) -> None:
    run = await _deployed(monkeypatch)
    run.coins["unread"] = True
    run.cache.orders.append(_order("O-entry", "BUY"))

    with capture_logs() as events:
        await run.host.flatten_positions(run.instance, "drawdown_breach")

    names = _names(events)
    assert "nt_spot_holding_unread" in names and "nt_spot_holding_needs_person" in names
    assert "nt_containment_confirmed" not in names


@pytest.mark.asyncio
@pytest.mark.parametrize("by_position", [True, False])
async def test_a_false_short_is_skipped_and_the_balance_says_whether_it_is_clear(
    monkeypatch, by_position
) -> None:
    run = await _deployed(monkeypatch, by_position=by_position)
    run.cache.positions.append(_short())
    run.cache.orders.extend([_order("O-buy", "BUY"), _order("O-close", "BUY", is_reduce_only=True)])

    with capture_logs() as events:
        for _ in range(3):
            await run.host.flatten_positions(run.instance, "drawdown_breach")

    assert run.strategy.closed == [] and _resting(run) == []
    names = _names(events)
    assert "nt_containment_confirmed" in names, "the account holds none"
    assert names.count("nt_false_spot_short_needs_person") == (1 if by_position else 0)


@pytest.mark.asyncio
async def test_a_report_that_was_not_signed_is_tried_again(monkeypatch) -> None:
    run = await _deployed(monkeypatch)
    run.cache.positions.append(_short())
    run.logs.fails = 1

    for _ in range(3):
        await run.host.flatten_positions(run.instance, "drawdown_breach")

    assert len(run.logs.facts) == 1


@pytest.mark.asyncio
async def test_what_else_is_held_is_still_closed(monkeypatch) -> None:
    run = await _deployed(monkeypatch)
    run.cache.positions.extend([_short(), _VenuePosition(instrument_id=_OTHER)])
    closed: list[str] = []

    def close(instrument_id: str) -> None:
        closed.append(instrument_id)
        run.cache.positions[:] = [
            item for item in run.cache.positions if item.instrument_id != instrument_id
        ]

    run.strategy.close_all_positions_with_fallback = close

    await run.host.flatten_positions(run.instance, "drawdown_breach")

    assert closed == [_OTHER]


@pytest.mark.asyncio
async def test_a_short_that_cannot_be_judged_is_asked_to_close(monkeypatch) -> None:
    """The gate asks the same question of the close and refuses it there."""
    run = await _deployed(monkeypatch)
    run.cache.positions.append(_short())
    run.boundary.unreadable = True

    with capture_logs() as events:
        await run.host.flatten_positions(run.instance, "drawdown_breach")

    assert run.strategy.closed == [_PAIR]
    assert "nt_false_spot_short_unjudged" in _names(events)


@pytest.mark.asyncio
async def test_a_margin_account_is_not_asked_for_coins(monkeypatch) -> None:
    """There a plain sale with no position opens a short, and a stop that only reduces stays."""
    run = await _deployed(monkeypatch)
    run.boundary.spot = False
    run.coins[_PAIR] = Decimal("0.3")
    run.cache.orders.extend(
        [_order("O-plain", "SELL"), _order("O-reduce", "SELL", is_reduce_only=True)]
    )

    with capture_logs() as events:
        await run.host.flatten_positions(run.instance, "drawdown_breach")

    assert _resting(run) == ["O-reduce"]
    assert "nt_containment_confirmed" in _names(events)


@pytest.mark.asyncio
async def test_a_person_is_asked_for_before_any_breaker_trips(monkeypatch) -> None:
    run = await _deployed(monkeypatch)
    run.cache.positions.append(_short())

    for _ in range(3):
        status = await run.host.get_engine_status(run.instance)

    assert status.position_count == 1
    assert [fact["message"] for fact in run.logs.facts] == ["false_spot_short_needs_person"]


# ---- stops -------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("offline", [False, True])
@pytest.mark.parametrize("policy", ["preserve", "flatten"])
async def test_a_stop_keeps_unknown_coins_with_their_stop(monkeypatch, policy, offline) -> None:
    run = await _deployed(monkeypatch, policy=policy, offline=offline)
    run.strategy.rests_exchange_protection = lambda: True
    run.coins[_PAIR] = Decimal("0.3")
    run.cache.orders.extend([_order("O-entry", "BUY"), _order("O-stop", "SELL")])
    node = run.strategy.node

    with capture_logs() as events:
        await run.host.stop(run.instance)

    assert run.strategy.prepared == ["preserve"]
    assert run.strategy.closed == [] and _resting(run) == ["O-stop"]
    assert node.disposed is True
    names = _names(events)
    assert names.count("nt_spot_holding_needs_person") == 1
    assert "nt_shutdown_preserve_left_for_a_person" in names
    assert not {"nt_shutdown_preserve_confirmed", "nt_shutdown_flatten_confirmed"} & set(names)
    assert ("nt_shutdown_flatten_left_as_preserve" in names) is (policy == "flatten")
    assert run.instance not in run.host._spot_views  # noqa: SLF001 - fixture wiring


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ["preserve", "flatten"])
async def test_a_strategy_that_trades_by_the_balance_keeps_its_coins(monkeypatch, policy) -> None:
    run = await _deployed(monkeypatch, policy=policy, by_position=False)
    run.coins[_PAIR] = Decimal("0.3")

    with capture_logs() as events:
        await run.host.stop(run.instance)

    (kept,) = [e for e in events if e["event"] == "nt_shutdown_preserve_confirmed"]
    assert kept["coins_without_position"] == {_PAIR: "0.3"}
    # Asked to sell everything, it still has them.
    assert len(run.logs.facts) == (1 if policy == "flatten" else 0)


@pytest.mark.asyncio
async def test_a_flatten_with_no_coins_left_is_confirmed_beside_a_false_short(monkeypatch) -> None:
    run = await _deployed(monkeypatch, policy="flatten")
    run.cache.positions.append(_short())
    run.cache.orders.append(_order("O-buy", "BUY"))

    with capture_logs() as events:
        await run.host.stop(run.instance)

    assert run.strategy.closed == [] and _resting(run) == []
    assert "nt_shutdown_flatten_confirmed" in _names(events)


@pytest.mark.asyncio
async def test_a_flatten_that_leaves_coins_is_not_confirmed(monkeypatch) -> None:
    run = await _deployed(monkeypatch, policy="flatten")
    run.cache.positions.append(_VenuePosition())

    def close(_instrument_id: str) -> None:
        run.cache.positions.clear()
        run.coins[_PAIR] = Decimal("0.3")

    run.strategy.close_all_positions_with_fallback = close

    with capture_logs() as events, pytest.raises(RuntimeError, match="timed out"):
        await run.host.stop(run.instance)

    assert "nt_shutdown_flatten_confirmed" not in _names(events)
    assert [fact["message"] for fact in run.logs.facts] == ["spot_holding_needs_person"]


@pytest.mark.asyncio
async def test_coins_that_show_after_the_last_close_are_reported_too(monkeypatch) -> None:
    run = await _deployed(monkeypatch, policy="flatten")
    run.cache.positions.append(_VenuePosition())
    run.strategy.close_all_positions_with_fallback = lambda _instrument_id: None

    def sold_in_part() -> None:
        run.cache.positions.clear()
        run.coins[_PAIR] = Decimal("0.3")

    asyncio.get_running_loop().call_later(0.4, sold_in_part)

    with pytest.raises(RuntimeError, match="timed out"):
        await run.host.stop(run.instance)

    assert [fact["message"] for fact in run.logs.facts] == ["spot_holding_needs_person"]


@pytest.mark.asyncio
async def test_a_sale_that_is_no_stop_makes_room_for_the_missing_stop(monkeypatch) -> None:
    run = await _deployed(monkeypatch)
    run.strategy.rests_exchange_protection = lambda: True
    run.cache.positions.append(_VenuePosition())
    target = _order("O-target", "SELL")
    target.order_type = "OrderType.LIMIT"
    run.cache.orders.extend([target, _order("O-old-stop", "SELL", strategy_id="EXTERNAL")])

    with pytest.raises(EngineStopUnprotected):
        await run.host.stop(run.instance)

    assert _resting(run) == ["O-old-stop"]


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["stopped", "ended", "released"])
async def test_the_next_run_says_it_again(monkeypatch, ending) -> None:
    run = await _deployed(monkeypatch)
    run.cache.positions.append(_short())
    run.coins[_PAIR] = Decimal("0.3")
    await run.host.flatten_positions(run.instance, "drawdown_breach")
    assert len(run.logs.facts) == 2

    if ending == "stopped":
        await run.host.stop(run.instance)
    elif ending == "released":
        # The way a stop takes where the account is leased: the run's end forgets nothing.
        runtime = run.host._active_nodes[run.instance]  # noqa: SLF001
        run.host._release_stopped_node(run.instance, runtime)  # noqa: SLF001
        runtime.handle.stop()
    else:
        run.strategy.node.handle().stop()
        for _ in range(20):
            await asyncio.sleep(0)
    assert not run.host.attached(run.instance)

    assert run.instance not in run.host._false_spot_shorts_said  # noqa: SLF001 - what a run left
    assert run.instance not in run.host._loose_coins_said  # noqa: SLF001 - what a run left


# ---- which coins are the deployment's ----------------------------------------------------


@pytest.mark.parametrize(
    ("balance", "bought", "position", "loose"),
    [
        ("0.3", "0.3", None, "0.3"),
        ("0.2997", "0.3", None, "0.2997"),  # the fee was taken in the coin
        ("5.3", "0.3", None, "0.3"),  # five were there before
        ("5", None, None, None),  # none of them this deployment's
        (None, "0.3", None, None),  # sold while the runner was down
        ("0.3", "0.3", "0.3", None),
        ("0.5", "0.5", "0.2", "0.3"),
        ("0.00001", "0.3", None, None),  # no order could sell it
    ],
)
def test_only_what_the_deployment_bought_and_still_has_counts(
    balance, bought, position, loose
) -> None:
    runtime = _Runtime(
        cache=_DustyCache(
            pairs=(SODEX_VBTC,),
            positions=[] if position is None else [_Position(VBTC, position)],
            account=_Account("CASH", {} if balance is None else {"VBTC": balance}),
            prices={VBTC: "80000"},
        ),
        portfolio=None,
    )
    provider = NtTradingNodeHost()._portfolio_snapshot_provider  # noqa: SLF001

    found = provider.coins_without_position(
        runtime, {} if bought is None else {VBTC: Decimal(bought)}
    )

    assert found == ({} if loose is None else {VBTC: Decimal(loose)})


@pytest.mark.parametrize("missing", ["account", "pair"])
def test_coins_that_cannot_be_judged_are_not_none(missing) -> None:
    cache = _DustyCache(
        pairs=() if missing == "pair" else (SODEX_VBTC,),
        positions=[],
        account=None if missing == "account" else _Account("CASH", {"VBTC": "1"}),
    )
    provider = NtTradingNodeHost()._portfolio_snapshot_provider  # noqa: SLF001

    with pytest.raises((ValueError, KeyError)):
        provider.coins_without_position(
            _Runtime(cache=cache, portfolio=None), {VBTC: Decimal("0.3")}
        )


def test_what_was_bought_outlives_the_runner(tmp_path) -> None:
    path = tmp_path / "runner.sqlite3"
    store, boundary, _breaker = _reservation_boundary(path, seed=True)
    fields = {"deployment_instance_id": INSTANCE_A}
    store.record_order_fill_sync(
        **fields,
        event_id="opened",
        client_order_id="entry",
        fill_notional=Decimal("50"),
        fill_quantity=Decimal("0.5"),
        position_id="position-1",
        instrument_id=_PAIR,
        side="BUY",
    )
    assert boundary.bought_quantities() == {_PAIR: Decimal("0.5")}
    store.record_position_reduction_fifo_sync(
        **fields,
        event_id="reduced",
        position_id="position-1",
        reduction_notional=Decimal("20"),
        reduction_quantity=Decimal("0.2"),
    )

    _store, again, _breaker = _reservation_boundary(path)

    assert again.bought_quantities() == {_PAIR: Decimal("0.3")}
    store.record_position_reduction_fifo_sync(
        **fields,
        event_id="closed",
        position_id="position-1",
        reduction_notional=Decimal("30"),
        reduction_quantity=Decimal("0.3"),
    )
    assert again.bought_quantities() == {}
