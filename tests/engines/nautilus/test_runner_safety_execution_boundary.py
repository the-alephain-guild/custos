from __future__ import annotations

import threading
from contextlib import nullcontext
from dataclasses import dataclass
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

pytest.importorskip("nautilus_trader")

from nautilus_trader.model import PriceType  # noqa: E402

from custos.core.fallback_breaker import FallbackBreaker, FallbackBreakerConfig  # noqa: E402
from custos.core.order_reservation_boundary import (
    ExecutionControlUnavailable,  # noqa: E402
    RunnerReservationBoundary,  # noqa: E402
)
from custos.core.reduce_only import REDUCE_ONLY_REFUSAL  # noqa: E402
from custos.core.runner_fact import RunnerStateAuthorityError  # noqa: E402
from custos.engines.nautilus.runner_safety import (  # noqa: E402
    NautilusCachedOrderSemantics,
    OrderRefusal,
    RunnerSafetyOrderGate,
    install_order_gate,
    install_recorded_order_gate,
)
from custos.engines.nautilus.strategy_hooks import StrategyHookUnsupported  # noqa: E402
from custos.engines.nautilus.venue_binance import (  # noqa: E402
    BINANCE_CLIENT_ORDER_ID_LEN_LIMIT,
)
from tests.test_execution_reservation_store import runtime_lease as runtime_lease  # noqa: E402

DEPLOYMENT_INSTANCE_ID = UUID("11111111-1111-4111-8111-111111111111")
POLICY_ID = UUID("22222222-2222-4222-8222-222222222222")


class _Store:
    def __init__(self, log: list[tuple]) -> None:
        self.log = log
        self.reject_reservation = False
        self.reservations: dict[str, SimpleNamespace] = {}

    def reserve_order_notional(self, **kwargs):
        self.log.append(("reserve", kwargs))
        if self.reject_reservation:
            raise RunnerStateAuthorityError("runner cap exceeded")
        snapshot = SimpleNamespace(
            client_order_id=kwargs["client_order_id"],
            reserved_notional=kwargs["requested_notional"],
        )
        self.reservations[kwargs["client_order_id"]] = snapshot
        return snapshot

    def load_order_reservation(self, runtime_id, client_order_id):
        del runtime_id
        return self.reservations[client_order_id]

    def has_order_reservation(self, runtime_id, client_order_id):
        del runtime_id
        return client_order_id in self.reservations

    def replace_order_reservation(self, **kwargs):
        self.log.append(("replace", kwargs))
        snapshot = SimpleNamespace(
            client_order_id=kwargs["client_order_id"],
            reserved_notional=kwargs["new_reserved_notional"],
        )
        self.reservations[kwargs["client_order_id"]] = snapshot
        return snapshot

    def release_order_reservation(self, **kwargs):
        self.log.append(("release", kwargs))
        return self.reservations.get(kwargs["client_order_id"])

    def record_order_fill(self, **kwargs):
        self.log.append(("fill", kwargs))
        return self.reservations.get(kwargs["client_order_id"])

    def record_position_reduction(self, **kwargs):
        self.log.append(("reduce", kwargs))
        return self.reservations.get(kwargs["client_order_id"])

    def record_position_reduction_fifo(self, **kwargs):
        self.log.append(("reduce_fifo", kwargs))
        return next(iter(self.reservations.values()), None)

    reserve_order_notional_sync = reserve_order_notional
    load_order_reservation_sync = load_order_reservation
    has_order_reservation_sync = has_order_reservation
    replace_order_reservation_sync = replace_order_reservation
    release_order_reservation_sync = release_order_reservation
    record_order_fill_sync = record_order_fill
    record_position_reduction_sync = record_position_reduction
    record_position_reduction_fifo_sync = record_position_reduction_fifo


@dataclass(frozen=True, slots=True)
class _NativePrice:
    """Stands in for nautilus ``Price`` so the doubles can refuse a bare Decimal."""

    value: Decimal


@dataclass(frozen=True, slots=True)
class _NativeQuantity:
    """Stands in for nautilus ``Quantity``, for the same reason."""

    value: Decimal


class _Semantics:
    def __init__(self) -> None:
        # What the canonical cache would hold, keyed by client order id. The real
        # semantics reads it back for a modification, which is identified by id.
        self.cached_orders: dict = {}

    def cached_order(self, client_order_id):
        return self.cached_orders.get(str(client_order_id))

    def order_notional(self, order) -> Decimal:
        return Decimal(str(order.notional))

    def modified_order_notional(self, intent) -> Decimal:
        # The real one reads the cached order and the requested quantity; this double
        # only needs the requested quantity, which is what the gate passes through.
        return Decimal(str(intent.quantity))

    def fill_notional(self, event) -> Decimal:
        return Decimal(str(event.notional))

    def fill_quantity(self, event) -> Decimal:
        return Decimal(str(event.quantity))

    def fill_leaves_quantity(self, event) -> Decimal | None:
        leaves = getattr(event, "leaves", None)
        return None if leaves is None else Decimal(str(leaves))

    def order_instrument_id(self, order) -> str:
        return str(getattr(order, "instrument_id", "INSTRUMENT"))

    def order_quantity(self, order) -> Decimal:
        return Decimal(str(getattr(order, "quantity", 0)))

    def order_is_risk_reducing(self, order, already_reducing: Decimal = Decimal(0)) -> bool:
        # This double declares reduce-only directly, so there is no position to
        # measure the claimed room against; the real semantics does that.
        del already_reducing
        return bool(order.reduce_only)

    def modified_order_quantity(self, intent) -> Decimal:
        order = self.cached_orders[str(intent.client_order_id)]
        quantity = intent.quantity if intent.quantity is not None else order.quantity
        return Decimal(str(quantity))

    def modified_order_is_risk_reducing(
        self, intent, already_reducing: Decimal = Decimal(0)
    ) -> bool:
        # Reduce-only is not something an amendment can change, and this double
        # declares it on the order; the real semantics measures the requested
        # quantity against the position.
        del already_reducing
        return bool(self.cached_orders[str(intent.client_order_id)].reduce_only)

    def modification_request(self, intent):
        order = self.cached_orders[str(intent.client_order_id)]
        quantity = intent.quantity if intent.quantity is not None else order.quantity
        return (Decimal(str(quantity)), intent.price, intent.trigger_price)

    @staticmethod
    def update_report(event):
        return (Decimal(str(event.quantity)), event.price, event.trigger_price)

    @staticmethod
    def event_is_reconciliation(event) -> bool:
        return bool(getattr(event, "reconciliation", False))

    @staticmethod
    def order_is_reduce_only(order) -> bool:
        return bool(order.reduce_only)

    @staticmethod
    def order_is_pending_update(order) -> bool:
        return bool(getattr(order, "is_pending_update", False))

    @staticmethod
    def order_is_closed(order) -> bool:
        return bool(getattr(order, "is_closed", False))

    @staticmethod
    def order_filled_quantity(order) -> Decimal:
        return Decimal(str(getattr(order, "filled_qty", 0)))

    def instrument_order_ids(self, instrument_id):
        return frozenset(
            key
            for key, order in self.cached_orders.items()
            if str(getattr(order, "instrument_id", "")) == str(instrument_id)
        )

    @staticmethod
    def has_open_position(_instrument_id) -> bool:
        return True

    def event_is_risk_reducing(self, event) -> bool:
        return bool(event.reduce_only)

    def event_exposure_source_order_id(self, event) -> str | None:
        return getattr(event, "exposure_source_order_id", None)

    def event_position_id(self, event) -> str | None:
        return getattr(event, "position_id", None)

    def event_instrument_id(self, event) -> str | None:
        return getattr(event, "instrument_id", None)

    def event_side(self, event) -> str | None:
        return getattr(event, "order_side", None)


class _Downstream:
    """The nautilus methods the gate wraps: reached only if the gate allows it.

    These stand where the execution client used to. In 2.0 the gate sits on the
    strategy, so what it lets through is a call to the strategy's own submit, and
    what it refuses simply never happens -- there is no rejection event to record
    because the order was never submitted (see the module docstring in
    ``runner_safety``).
    """

    def __init__(self, log: list[tuple]) -> None:
        self.log = log

    def submit_order(self, order, *_args, **_kwargs) -> None:
        self.log.append(("submit", order.client_order_id))

    def submit_order_list(self, order_list, *_args, **_kwargs) -> None:
        self.log.append(("submit_list", tuple(o.client_order_id for o in order_list.orders)))

    def modify_order(self, client_order_id, *_args, **_kwargs) -> None:
        # 2.0 passes the id, not the order.
        self.log.append(("modify_upstream", str(client_order_id)))


def _gate(
    boundary,
    refusals: list[OrderRefusal] | None = None,
    *,
    client_order_id_len_limit: int | None = BINANCE_CLIENT_ORDER_ID_LEN_LIMIT,
) -> RunnerSafetyOrderGate:
    # The Binance cap by default because that is the venue these cases are about; the
    # parameter is here so a case can ask what a venue with no measured cap does.
    return RunnerSafetyOrderGate(
        boundary=boundary,
        client_order_id_len_limit=client_order_id_len_limit,
        on_refusal=(refusals if refusals is None else refusals.append),
    )


class _GatedStrategy:
    """A strategy shaped enough for the gate to be installed on it."""

    config = SimpleNamespace(
        manage_contingent_orders=False,
        manage_gtd_expiry=False,
        manage_stop=False,
    )

    def __init__(self) -> None:
        self.submitted: list = []

    def submit_order(self, order, *_args, **_kwargs) -> None:
        self.submitted.append(order)

    def submit_order_list(self, order_list, *_args, **_kwargs) -> None:
        self.submitted.extend(order_list.orders)

    def modify_order(self, order, *_args, **_kwargs) -> None:
        self.submitted.append(order)

    def modify_orders(self, updates, *_args, **_kwargs) -> None:
        # The real Strategy has this; a double without it would let the installer's
        # fail-loud check hide that the gate is not covering it.
        self.submitted.append(updates)

    def market_exit(self, *_args, **_kwargs) -> None:
        self.submitted.append("market_exit")

    def cancel_order(self, order, *_args, **_kwargs) -> None: ...

    def cancel_orders(self, orders, *_args, **_kwargs) -> None: ...

    def cancel_all_orders(self, instrument_id, *_args, **_kwargs) -> None: ...

    def close_position(self, position, *_args, **_kwargs) -> None: ...

    def close_all_positions(self, *_args, **_kwargs) -> None: ...


def _order(
    client_order_id: str,
    *,
    notional: str = "25",
    quantity: str = "1",
    reduce_only: bool = False,
    emulation_trigger=None,
    exec_algorithm_id=None,
):
    return SimpleNamespace(
        client_order_id=client_order_id,
        strategy_id="STRATEGY-001",
        instrument_id="BTCUSDT-PERP.BINANCE",
        side="OrderSide.BUY",
        notional=notional,
        quantity=quantity,
        reduce_only=reduce_only,
        emulation_trigger=emulation_trigger,
        exec_algorithm_id=exec_algorithm_id,
    )


def _breaker() -> FallbackBreaker:
    return FallbackBreaker(
        FallbackBreakerConfig(
            max_notional=Decimal("1000"),
            max_drawdown_pct=Decimal("10"),
        )
    )


def test_a_failed_refusal_record_freezes_subsequent_risk_but_preserves_reduction() -> None:
    store = _Store([])
    breaker = _breaker()

    def unavailable(_refusal: OrderRefusal) -> None:
        raise OSError("execution records unavailable")

    gate = RunnerSafetyOrderGate(
        boundary=_boundary(store, fallback_breaker=breaker),
        client_order_id_len_limit=5,
        on_refusal=unavailable,
    )
    submitted: list = []
    assert gate.submit_order(submitted.append, _order("too-long")) is False
    assert breaker.frozen
    assert gate.submit_order(submitted.append, _order("next")) is False
    assert gate.submit_order(submitted.append, _order("exit", reduce_only=True)) is True
    assert [str(order.client_order_id) for order in submitted] == ["exit"]


def test_the_installed_gate_records_refusals_without_a_platform_bridge() -> None:
    records: list[dict] = []

    class Recorder:
        def record_local_refusal(self, **fields):
            records.append(fields)

    strategy = _GatedStrategy()
    install_recorded_order_gate(
        strategy,
        cache=None,
        boundary=_boundary(_Store([])),
        recorder=Recorder(),
        on_recording_failure=lambda reason: pytest.fail(reason),
        client_order_id_len_limit=5,
        account_model="margin",
        venue=None,
    )
    strategy.submit_order(_order("too-long"))
    assert strategy.submitted == []
    assert records[0]["client_order_id"] == "too-long"
    strategy.submit_order(_order("ok"))
    assert [str(order.client_order_id) for order in strategy.submitted] == ["ok"]


def test_installing_an_unrecorded_gate_is_refused() -> None:
    with pytest.raises(RuntimeError, match="execution record"):
        install_recorded_order_gate(
            _GatedStrategy(),
            cache=None,
            boundary=_boundary(_Store([])),
            recorder=None,
            on_recording_failure=lambda reason: pytest.fail(reason),
            client_order_id_len_limit=None,
            account_model="margin",
            venue=None,
        )


@pytest.mark.parametrize(
    "method",
    [
        "submit_order",
        "submit_order_list",
        "modify_order",
        "close_position",
        "close_all_positions",
        "cancel_order",
        "cancel_orders",
        "cancel_all_orders",
    ],
)
def test_an_old_process_cannot_execute_even_reductions_or_cancellations(runtime_lease, method):
    strategy = _GatedStrategy()
    for name in (
        "close_position",
        "close_all_positions",
        "cancel_order",
        "cancel_orders",
        "cancel_all_orders",
    ):
        setattr(strategy, name, lambda *args, **kwargs: strategy.submitted.append("dispatched"))
    order = _order("exit", reduce_only=True)
    semantics = _Semantics()
    semantics.cached_orders["exit"] = order
    boundary = RunnerReservationBoundary(
        store=_Store([]),
        runtime_id=runtime_lease.fence.run_id,
        policy_id=POLICY_ID,
        fallback_breaker=_breaker(),
        trading_mode="live",
        semantics=semantics,
        control_guard=runtime_lease,
    )
    install_order_gate(
        strategy, RunnerSafetyOrderGate(boundary=boundary, client_order_id_len_limit=None)
    )
    runtime_lease.close()
    arguments = {
        "submit_order": (order,),
        "submit_order_list": (SimpleNamespace(orders=[order]),),
        "modify_order": ("exit",),
        "close_position": (object(),),
        "close_all_positions": ("BTCUSD.PAPERTRADE",),
        "cancel_order": ("exit",),
        "cancel_orders": (["exit"],),
        "cancel_all_orders": ("BTCUSD.PAPERTRADE",),
    }
    getattr(strategy, method)(*arguments[method])
    assert strategy.submitted == []


@pytest.mark.parametrize(
    "method,prefix",
    [
        ("close_position", (object(), None, None, None)),
        ("close_all_positions", ("BTCUSD.PAPERTRADE", None, None, None, None)),
    ],
)
def test_positional_false_cannot_turn_a_native_close_into_new_risk(method, prefix):
    gate = _gate(_boundary(_Store([])))
    dispatched = []
    getattr(gate, method)(lambda *args, **kwargs: dispatched.append(args), *prefix, False)
    assert dispatched == []


def test_a_current_controller_can_reduce_when_risk_storage_is_unavailable(runtime_lease):
    from custos.core.runtime_authority import RuntimeStorageUnavailable

    runtime_lease.state_store.path.unlink()
    with pytest.raises(RuntimeStorageUnavailable):
        runtime_lease.assert_current()
    strategy = _GatedStrategy()
    store = _Store([])
    boundary = RunnerReservationBoundary(
        store=store,
        runtime_id=runtime_lease.fence.run_id,
        policy_id=POLICY_ID,
        fallback_breaker=_breaker(),
        trading_mode="live",
        semantics=_Semantics(),
        control_guard=runtime_lease,
    )
    install_order_gate(
        strategy, RunnerSafetyOrderGate(boundary=boundary, client_order_id_len_limit=None)
    )
    strategy.submit_order(_order("exit", reduce_only=True))
    assert [str(order.client_order_id) for order in strategy.submitted] == ["exit"]
    assert store.reservations == {}


def test_control_revoked_inside_reservation_cannot_reach_dispatch(runtime_lease):
    class ClosingStore(_Store):
        def reserve_order_notional_sync(self, **fields):
            result = super().reserve_order_notional_sync(**fields)
            runtime_lease.close()
            return result

    store = ClosingStore([])
    boundary = RunnerReservationBoundary(
        store=store,
        runtime_id=runtime_lease.fence.run_id,
        policy_id=POLICY_ID,
        fallback_breaker=_breaker(),
        trading_mode="live",
        semantics=_Semantics(),
        control_guard=runtime_lease,
    )
    submitted = []
    assert _gate(boundary).submit_order(submitted.append, _order("entry")) is False
    assert submitted == []
    assert "entry" in store.reservations


@pytest.mark.parametrize("retirement", ["retire", "close"])
def test_retirement_waits_for_an_in_flight_dispatch(runtime_lease, retirement):
    reserving, release, retiring, retired = (threading.Event() for _ in range(4))
    calls, errors = [], []

    class BlockingStore(_Store):
        def reserve_order_notional_sync(self, **fields):
            result = super().reserve_order_notional_sync(**fields)
            reserving.set()
            if not release.wait(5):
                raise TimeoutError("test reservation was not released")
            return result

    boundary = RunnerReservationBoundary(
        store=BlockingStore([]),
        runtime_id=runtime_lease.fence.run_id,
        policy_id=POLICY_ID,
        fallback_breaker=_breaker(),
        trading_mode="live",
        semantics=_Semantics(),
        control_guard=runtime_lease,
    )

    def submit():
        try:
            _gate(boundary).submit_order(lambda order: calls.append("dispatch"), _order("entry"))
        except Exception as error:
            errors.append(error)

    def retire():
        retiring.set()
        try:
            getattr(runtime_lease, retirement)()
            calls.append("retired")
        except Exception as error:
            errors.append(error)
        finally:
            retired.set()

    sender = threading.Thread(target=submit)
    controller = threading.Thread(target=retire)
    sender.start()
    assert reserving.wait(3)
    controller.start()
    assert retiring.wait(3)
    try:
        assert not retired.wait(0.1)
    finally:
        release.set()
        sender.join(5)
        controller.join(5)
    assert not sender.is_alive() and not controller.is_alive()
    assert errors == []
    assert calls == ["dispatch", "retired"]


def test_an_execution_body_control_error_is_not_swallowed_as_pre_dispatch_refusal(runtime_lease):
    boundary = RunnerReservationBoundary(
        store=_Store([]),
        runtime_id=runtime_lease.fence.run_id,
        policy_id=POLICY_ID,
        fallback_breaker=_breaker(),
        trading_mode="live",
        semantics=_Semantics(),
        control_guard=runtime_lease,
    )
    failure = ExecutionControlUnavailable("execution body failed")

    def failed_cancel():
        raise failure

    with pytest.raises(ExecutionControlUnavailable) as caught:
        _gate(boundary).cancel(failed_cancel)
    assert caught.value is failure
    with runtime_lease.control_action():
        runtime_lease.assert_current()


@pytest.mark.parametrize("operation", ["submit", "list", "modify"])
def test_a_failed_compensation_preserves_the_original_execution_error(runtime_lease, operation):
    store = _Store([])
    semantics = _Semantics()
    order = _order("entry", notional="25")
    semantics.cached_orders["entry"] = order
    if operation == "modify":
        store.reserve_order_notional_sync(client_order_id="entry", requested_notional=Decimal("25"))
    boundary = RunnerReservationBoundary(
        store=store,
        runtime_id=runtime_lease.fence.run_id,
        policy_id=POLICY_ID,
        fallback_breaker=_breaker(),
        trading_mode="live",
        semantics=semantics,
        control_guard=runtime_lease,
    )
    gate = _gate(boundary)
    failure = OSError("submission result is unknown")

    def uncertain(*args, **kwargs):
        runtime_lease.close()
        raise failure

    with pytest.raises(OSError) as caught:
        if operation == "submit":
            gate.submit_order(uncertain, order)
        elif operation == "list":
            gate.submit_order_list(uncertain, SimpleNamespace(orders=[order]))
        else:
            gate.modify_order(uncertain, "entry", quantity=Decimal("30"))
    assert caught.value is failure
    assert "entry" in store.reservations
    assert boundary.fallback_breaker.frozen


def test_market_order_uses_the_subscribed_mark_when_mid_price_is_unavailable() -> None:
    class Instrument:
        """As demanding as the real thing about the types it is handed.

        A real instrument raises ``TypeError: 'Decimal' object is not an instance of
        'Price'``. The double used to accept Decimal, which is exactly why the
        notional path could pass one for so long.
        """

        @staticmethod
        def make_qty(value):
            return _NativeQuantity(Decimal(str(value)))

        @staticmethod
        def make_price(value):
            return _NativePrice(Decimal(str(value)))

        @staticmethod
        def notional_value(quantity, price):
            if not isinstance(quantity, _NativeQuantity):
                raise TypeError("'Decimal' object is not an instance of 'Quantity'")
            if not isinstance(price, _NativePrice):
                raise TypeError("'Decimal' object is not an instance of 'Price'")
            return quantity.value * price.value

    class Cache:
        @staticmethod
        def instrument(_instrument_id):
            return Instrument()

        @staticmethod
        def mark_price(_instrument_id):
            return SimpleNamespace(value=Decimal("63706.50"))

        @staticmethod
        def price(_instrument_id, _price_type):
            return None

    semantics = NautilusCachedOrderSemantics(Cache())
    order = SimpleNamespace(
        instrument_id="BTCUSDT-PERP.BINANCE",
        quantity="0.0070",
        price=None,
        trigger_price=None,
        is_quote_quantity=False,
    )

    assert semantics.order_notional(order) == Decimal("445.945500")


def test_plain_opposite_order_matching_one_open_position_is_risk_reducing() -> None:
    position = SimpleNamespace(
        is_closed=False,
        is_long=False,
        is_short=True,
        quantity=Decimal("1"),
        strategy_id="STRATEGY-001",
    )

    class Cache:
        @staticmethod
        def positions_open(*, instrument_id):
            assert instrument_id == "BTCUSDT-PERP.BINANCE"
            return [position]

        @staticmethod
        def orders(*, instrument_id):
            assert instrument_id == "BTCUSDT-PERP.BINANCE"
            return []

    semantics = NautilusCachedOrderSemantics(Cache())
    close = SimpleNamespace(
        client_order_id="plain-close",
        is_reduce_only=False,
        is_quote_quantity=False,
        instrument_id="BTCUSDT-PERP.BINANCE",
        strategy_id="STRATEGY-001",
        side="OrderSide.BUY",
        quantity=Decimal("1"),
    )

    assert semantics.order_is_risk_reducing(close) is True
    close.quantity = Decimal("1.001")
    assert semantics.order_is_risk_reducing(close) is False
    close.quantity = Decimal("1")
    close.side = "OrderSide.SELL"
    assert semantics.order_is_risk_reducing(close) is False


def test_verified_plain_close_skips_new_risk_reservation_and_reports_dispatch() -> None:
    log: list[tuple] = []
    store = _Store(log)
    store.reject_reservation = True
    position = SimpleNamespace(
        is_closed=False,
        is_long=False,
        is_short=True,
        quantity=Decimal("1"),
        strategy_id="STRATEGY-001",
    )
    cache = SimpleNamespace(positions_open=lambda **_kwargs: [position], orders=lambda **_: [])
    boundary = RunnerReservationBoundary(
        store=store,
        runtime_id=DEPLOYMENT_INSTANCE_ID,
        policy_id=POLICY_ID,
        fallback_breaker=_breaker(),
        trading_mode="testnet",
        semantics=NautilusCachedOrderSemantics(cache),
    )
    gate = _gate(boundary)
    order = SimpleNamespace(
        client_order_id="plain-close",
        strategy_id="STRATEGY-001",
        instrument_id="BTCUSDT-PERP.BINANCE",
        side="OrderSide.BUY",
        quantity=Decimal("1"),
        is_quote_quantity=False,
        is_reduce_only=False,
        emulation_trigger=None,
        exec_algorithm_id=None,
    )

    dispatched = gate.submit_order(_Downstream(log).submit_order, order)

    assert dispatched is True
    assert [entry[0] for entry in log] == ["submit"]


def _boundary(
    store: _Store,
    *,
    fallback_breaker: FallbackBreaker | None = None,
) -> RunnerReservationBoundary:
    return RunnerReservationBoundary(
        store=store,
        runtime_id=DEPLOYMENT_INSTANCE_ID,
        policy_id=POLICY_ID,
        fallback_breaker=fallback_breaker or _breaker(),
        trading_mode="testnet",
        semantics=_Semantics(),
    )


def test_direct_submit_reserves_before_the_order_leaves() -> None:
    log: list[tuple] = []
    downstream = _Downstream(log)
    gate = _gate(_boundary(_Store(log)))

    gate.submit_order(downstream.submit_order, _order("order-1"))

    assert [entry[0] for entry in log] == ["reserve", "submit"]
    assert log[0][1]["runtime_id"] == DEPLOYMENT_INSTANCE_ID
    assert log[0][1]["policy_id"] == POLICY_ID
    assert log[0][1]["requested_notional"] == Decimal("25")


def test_a_reduce_only_deployment_closes_but_does_not_add() -> None:
    log: list[tuple] = []
    refusals: list[OrderRefusal] = []
    downstream = _Downstream(log)
    boundary = _boundary(_Store(log))
    gate = _gate(boundary, refusals)
    first, second = uuid4(), uuid4()
    boundary.enter_reduce_only(first)

    assert gate.submit_order(downstream.submit_order, _order("entry")) is False
    assert [row.reason_code for row in refusals] == [REDUCE_ONLY_REFUSAL]
    assert gate.submit_order(downstream.submit_order, _order("exit", reduce_only=True)) is True
    assert [entry[0] for entry in log] == ["submit"]

    # A release names what it releases: one that was entered since stays.
    boundary.enter_reduce_only(second)
    boundary.leave_reduce_only(first)
    assert boundary.reduce_only == second
    assert gate.submit_order(downstream.submit_order, _order("entry-2")) is False
    boundary.leave_reduce_only(second)
    assert boundary.reduce_only is None
    assert gate.submit_order(downstream.submit_order, _order("entry-3")) is True


def test_every_reason_an_entry_would_be_refused_is_named() -> None:
    log: list[tuple] = []
    breaker = _breaker()
    boundary = _boundary(_Store(log), fallback_breaker=breaker)
    assert boundary.new_exposure_refusals() == ()
    breaker.fail_closed("portfolio_snapshot_unreliable")
    boundary.hold_new_exposure(True)
    boundary.enter_reduce_only(uuid4())
    named = ("breaker_frozen", "new_exposure_held", "reduce_only")
    assert boundary.new_exposure_refusals() == named
    # It asks; it reserves nothing and sends nothing.
    assert log == []


def test_a_capped_order_is_not_submitted_and_the_refusal_is_reported() -> None:
    """Nautilus produces no event for this, so the report is the only record."""
    log: list[tuple] = []
    store = _Store(log)
    store.reject_reservation = True
    refusals: list[OrderRefusal] = []
    gate = _gate(_boundary(store), refusals)

    dispatched = gate.submit_order(_Downstream(log).submit_order, _order("order-denied"))

    assert dispatched is False
    assert [entry[0] for entry in log] == ["reserve"], "the order reached the venue"
    assert refusals == [
        OrderRefusal(
            client_order_id="order-denied",
            instrument_id="BTCUSDT-PERP.BINANCE",
            side="buy",
            reason_code="custos_runner_notional_policy_rejected",
        )
    ]


def test_unexpected_safety_failure_is_not_mislabeled_as_a_notional_rejection() -> None:
    class BrokenBoundary:
        def dispatch_control(self):
            return nullcontext()

        @staticmethod
        def before_submit_order(_command):
            raise AttributeError("simulated boundary ABI failure")

    refusals: list[OrderRefusal] = []
    gate = _gate(BrokenBoundary(), refusals)

    gate.submit_order(_Downstream([]).submit_order, _order("safety-unavailable"))

    assert refusals[0].reason_code == "custos_runner_safety_boundary_unavailable"


def test_a_risk_reducing_order_is_never_blocked() -> None:
    log: list[tuple] = []
    store = _Store(log)
    store.reject_reservation = True
    refusals: list[OrderRefusal] = []
    gate = _gate(_boundary(store), refusals)

    gate.submit_order(
        _Downstream(log).submit_order,
        _order("reduce-1", notional="500", reduce_only=True),
    )

    assert [entry[0] for entry in log] == ["submit"]
    assert refusals == []


def test_a_frozen_breaker_preserves_cancellation_for_the_current_controller() -> None:
    strategy = _GatedStrategy()
    calls = []
    for name in ("cancel_order", "cancel_orders", "cancel_all_orders"):
        setattr(strategy, name, lambda *args, **kwargs: calls.append(args))
    breaker = _breaker()
    breaker.fail_closed("portfolio_snapshot_unreliable")
    install_order_gate(strategy, _gate(_boundary(_Store([]), fallback_breaker=breaker)))
    strategy.cancel_order("order-1")
    strategy.cancel_orders(["order-1"])
    strategy.cancel_all_orders("BTCUSD.PAPERTRADE")
    assert len(calls) == 3


def test_held_new_exposure_refuses_entries_only_and_ends_without_an_operator() -> None:
    log: list[tuple] = []
    refusals: list[OrderRefusal] = []
    downstream = _Downstream(log)
    boundary = _boundary(_Store(log))
    gate = _gate(boundary, refusals)

    boundary.hold_new_exposure(True)
    gate.submit_order(downstream.submit_order, _order("entry-while-held"))
    gate.submit_order(downstream.submit_order, _order("exit-while-held", reduce_only=True))
    assert [entry[0] for entry in log] == ["submit"], "an entry reserved or left while held"
    assert [(r.client_order_id, r.reason_code) for r in refusals] == [
        ("entry-while-held", "custos_runner_new_exposure_held")
    ]
    assert boundary.fallback_breaker.allows_new_orders(), "a hold is not a freeze"

    boundary.hold_new_exposure(False)
    gate.submit_order(downstream.submit_order, _order("entry-after"))
    assert [entry[0] for entry in log] == ["submit", "reserve", "submit"]


def test_frozen_breaker_refuses_risk_increasing_but_not_reduce_only() -> None:
    log: list[tuple] = []
    breaker = _breaker()
    breaker.fail_closed("portfolio_snapshot_unreliable")
    refusals: list[OrderRefusal] = []
    downstream = _Downstream(log)
    gate = _gate(_boundary(_Store(log), fallback_breaker=breaker), refusals)

    gate.submit_order(downstream.submit_order, _order("risk-increasing"))
    gate.submit_order(downstream.submit_order, _order("reduce-only", reduce_only=True))

    assert [entry[0] for entry in log] == ["submit"]
    assert refusals[0].client_order_id == "risk-increasing"
    assert refusals[0].reason_code == "custos_runner_fallback_breaker_frozen"


def test_frozen_breaker_allows_reduce_only_modification_without_reservation() -> None:
    log: list[tuple] = []
    breaker = _breaker()
    breaker.fail_closed("portfolio_snapshot_unreliable")
    refusals: list[OrderRefusal] = []
    downstream = _Downstream(log)
    gate = _gate(_boundary(_Store(log), fallback_breaker=breaker), refusals)
    order = _order("protective", reduce_only=True)

    gate.submit_order(downstream.submit_order, order)
    # 2.0 identifies the order to modify by id; its risk semantics is read back from
    # the cache, so the cache is what has to know about it.
    boundary = gate._boundary  # noqa: SLF001 - harness wiring
    boundary._semantics.cached_orders["protective"] = order  # noqa: SLF001
    gate.modify_order(downstream.modify_order, "protective", trigger_price=Decimal("99"))

    assert [entry[0] for entry in log] == ["submit", "modify_upstream"]
    assert refusals == []


def test_modify_reserves_new_notional_before_upstream() -> None:
    log: list[tuple] = []
    store = _Store(log)
    store.reserve_order_notional(
        event_id="seed",
        runtime_id=DEPLOYMENT_INSTANCE_ID,
        client_order_id="order-2",
        policy_id=POLICY_ID,
        requested_notional=Decimal("10"),
    )
    log.clear()
    gate = _gate(_boundary(store))

    cached = SimpleNamespace(
        client_order_id="order-2",
        strategy_id="STRATEGY-001",
        instrument_id="BTCUSDT-PERP.BINANCE",
        venue_order_id="venue-2",
        notional="40",
        quantity="10",
        reduce_only=False,
        is_pending_update=False,
    )
    gate._boundary._semantics.cached_orders["order-2"] = cached  # noqa: SLF001

    def modify(client_order_id, *args, **kwargs):
        _Downstream(log).modify_order(client_order_id, *args, **kwargs)
        # NautilusTrader marks the order pending inside the call; without that the
        # gate reads the amendment as never sent and takes the reservation back.
        cached.is_pending_update = True

    gate.modify_order(modify, "order-2", "40")

    assert [entry[0] for entry in log] == ["replace", "modify_upstream"]
    assert log[0][1]["new_reserved_notional"] == Decimal("40")


class OrderFilled:
    def __init__(
        self,
        *,
        reduce_only: bool = False,
        exposure_source_order_id: str | None = None,
    ) -> None:
        self.event_id = "fill-event-1"
        self.client_order_id = "order-3"
        self.notional = "7"
        self.quantity = "0.007"
        self.reduce_only = reduce_only
        self.exposure_source_order_id = exposure_source_order_id

    @classmethod
    def to_dict(cls, event):
        return {
            "event_id": event.event_id,
            "client_order_id": event.client_order_id,
        }


class OrderCanceled:
    event_id = "cancel-event-1"
    client_order_id = "order-3"

    @classmethod
    def to_dict(cls, event):
        return {
            "event_id": event.event_id,
            "client_order_id": event.client_order_id,
        }


class _Forwarder:
    """Stands in for the host's event forwarder, which replaced the message bus."""

    def __init__(self) -> None:
        self.order_sinks: list = []
        self.position_sinks: list = []

    def add_order_sink(self, _name: str, sink) -> None:
        self.order_sinks.append(sink)

    def add_position_sink(self, _name: str, sink) -> None:
        self.position_sinks.append(sink)


def test_order_events_advance_fill_and_cancel_reservations() -> None:
    log: list[tuple] = []
    store = _Store(log)
    store.reserve_order_notional(
        event_id="seed",
        runtime_id=DEPLOYMENT_INSTANCE_ID,
        client_order_id="order-3",
        policy_id=POLICY_ID,
        requested_notional=Decimal("25"),
    )
    log.clear()
    boundary = _boundary(store)
    forwarder = _Forwarder()
    boundary.bootstrap(forwarder)

    (handler,) = forwarder.order_sinks
    handler(OrderFilled())
    handler(OrderCanceled())

    assert [entry[0] for entry in log] == ["fill", "release"]
    assert log[0][1]["fill_notional"] == Decimal("7")
    assert log[0][1]["fill_quantity"] == Decimal("0.007")
    assert log[1][1]["reason"] == "canceled"


def test_terminal_event_without_a_reservation_is_a_safe_noop() -> None:
    log: list[tuple] = []
    boundary = _boundary(_Store(log))

    boundary.on_order_event(OrderCanceled())

    assert log == []


def test_reduce_only_fill_releases_open_exposure_when_reservation_exists() -> None:
    log: list[tuple] = []
    store = _Store(log)
    store.reserve_order_notional(
        event_id="seed",
        runtime_id=DEPLOYMENT_INSTANCE_ID,
        client_order_id="order-3",
        policy_id=POLICY_ID,
        requested_notional=Decimal("0"),
    )
    log.clear()
    boundary = _boundary(store)

    boundary.on_order_event(OrderFilled(reduce_only=True, exposure_source_order_id="order-3"))

    assert [entry[0] for entry in log] == ["reduce"]
    assert log[0][1]["reduction_notional"] == Decimal("7")
    assert log[0][1]["reduction_quantity"] == Decimal("0.007")


def test_unattributed_reduce_only_fill_freezes_new_risk_without_raising() -> None:
    log: list[tuple] = []
    breaker = _breaker()
    boundary = _boundary(_Store(log), fallback_breaker=breaker)
    boundary.before_submit_order(
        SimpleNamespace(order=_order("order-3", reduce_only=True), id="reduce-submit")
    )

    boundary.on_order_event(OrderFilled(reduce_only=True))

    assert breaker.frozen is True
    assert log == []


def test_fill_accounting_failure_freezes_new_risk_without_killing_event_loop() -> None:
    class BrokenFillStore(_Store):
        def record_order_fill_sync(self, **kwargs):
            raise RunnerStateAuthorityError("simulated post-trade accounting mismatch")

    log: list[tuple] = []
    store = BrokenFillStore(log)
    store.reserve_order_notional(
        event_id="seed",
        runtime_id=DEPLOYMENT_INSTANCE_ID,
        client_order_id="order-3",
        policy_id=POLICY_ID,
        requested_notional=Decimal("25"),
    )
    breaker = _breaker()
    boundary = _boundary(store, fallback_breaker=breaker)

    boundary.on_order_event(OrderFilled())

    assert breaker.frozen is True


def test_foreign_risk_increasing_fill_is_ignored_without_freezing_this_instance() -> None:
    log: list[tuple] = []
    breaker = _breaker()
    boundary = _boundary(_Store(log), fallback_breaker=breaker)

    boundary.on_order_event(OrderFilled())

    assert breaker.frozen is False
    assert log == []


def test_foreign_reduce_only_fill_is_ignored_without_freezing_this_instance() -> None:
    log: list[tuple] = []
    breaker = _breaker()
    boundary = _boundary(_Store(log), fallback_breaker=breaker)

    boundary.on_order_event(OrderFilled(reduce_only=True, exposure_source_order_id="foreign-entry"))

    assert breaker.frozen is False
    assert log == []


def test_an_id_the_venue_would_refuse_is_rejected_here_instead() -> None:
    """The venue's id-length limit is enforced at the boundary, not just in the builder.

    The id's shape is decided where the strategy config is built, and that is the only
    place it can be decided — the flags are read-only on the strategy. Which makes it a
    convention: a signed artifact whose adapter builds its own config, or a strategy
    passing an explicit client_order_id, reaches the venue without consulting that
    builder and reproduces the rejection of every order.

    Enforced here, that becomes an invariant regardless of who built the config, and the
    failure is local and named rather than a venue answering -4015 to everything.
    """

    log: list[tuple] = []
    refusals: list[OrderRefusal] = []
    gate = _gate(_boundary(_Store(log)), refusals)

    # The exact id the venue refused: 44 characters, the shape before the fix.
    refused = "O-20260730-044937-dcb00e520b45569e83b0-000-2"
    gate.submit_order(_Downstream(log).submit_order, _order(refused))

    assert log == [], "the order reached the reservation or the venue despite an unusable id"
    assert [refusal.reason_code for refusal in refusals] == [
        "custos_runner_client_order_id_too_long_for_venue"
    ], "refused for the wrong reason, so the cause would not be diagnosable from the record"


def test_the_boundary_lets_the_shape_the_builder_produces_through() -> None:
    """The guard must not reject what the fix produces, or it would block every order."""

    log: list[tuple] = []
    refusals: list[OrderRefusal] = []
    gate = _gate(_boundary(_Store(log)), refusals)

    # A hyphen-free UUID, which is what build_nautilus_base_config now asks for.
    gate.submit_order(_Downstream(log).submit_order, _order("33e0789d38f9419aa8a0e00e98d07878"))

    assert [entry[0] for entry in log] == ["reserve", "submit"]
    assert refusals == []


def test_one_unusable_id_fails_the_whole_order_list() -> None:
    """A partly-submitted bracket is worse than none: the venue would refuse that leg."""

    log: list[tuple] = []
    refusals: list[OrderRefusal] = []
    gate = _gate(_boundary(_Store(log)), refusals)
    orders = (
        _order("33e0789d38f9419aa8a0e00e98d07878"),
        _order("O-20260730-044937-dcb00e520b45569e83b0-000-2"),
    )

    gate.submit_order_list(
        _Downstream(log).submit_order_list,
        SimpleNamespace(orders=orders),
    )

    assert log == [], "part of the list reached the venue"
    assert len(refusals) == 2, "both legs must be refused, not only the unusable one"
    assert {refusal.reason_code for refusal in refusals} == {
        "custos_runner_client_order_id_too_long_for_venue"
    }


# ---------------------------------------------------------------------------
# What holds the gate's coverage together
#
# 1.x wrapped the execution client, so every command crossed the guard whatever
# sent it. 2.0 has no seat there for python, and the strategy edge does not have
# that property for free: nautilus can submit on the strategy's behalf. Each way
# it can is closed below, and these are the tests that say so.
# ---------------------------------------------------------------------------


def test_the_gate_sits_on_every_outbound_method() -> None:
    strategy = _GatedStrategy()

    install_order_gate(strategy, _gate(_boundary(_Store([]))))

    # Installed hooks live on the instance; anything still resolving to the class is
    # a path the gate never took over.
    for wrapped in ("submit_order", "submit_order_list", "modify_order", "market_exit"):
        assert wrapped in vars(strategy), (
            f"{wrapped} still reaches nautilus without passing the gate"
        )


def test_unsigned_boundary_does_not_bind_a_platform_native_control_factory() -> None:
    class DeliveryAware(_GatedStrategy):
        def _bind_control_delivery(self, _factory):
            pytest.fail("an independent boundary must not manufacture a platform owner binding")

    strategy = DeliveryAware()
    log: list[tuple] = []
    install_order_gate(strategy, _gate(_boundary(_Store(log))))
    order = _order("independent-order")
    strategy.submit_order(order)
    assert strategy.submitted == [order]
    assert [entry[0] for entry in log] == ["reserve"]


def test_a_strategy_that_lets_nautilus_submit_for_it_is_refused() -> None:
    """The order manager submits contingent and emulated orders from inside the
    engine, where the gate is not. The switch defaults off; this is what makes
    'defaults off' into 'is off'."""
    strategy = _GatedStrategy()
    strategy.config = SimpleNamespace(
        manage_contingent_orders=True,
        manage_gtd_expiry=False,
        manage_stop=False,
    )

    with pytest.raises(StrategyHookUnsupported, match="manage_contingent_orders"):
        install_order_gate(strategy, _gate(_boundary(_Store([]))))


@pytest.mark.parametrize(
    "switch",
    ["manage_contingent_orders", "manage_gtd_expiry", "manage_stop"],
)
def test_each_bypass_switch_is_refused_on_its_own(switch: str) -> None:
    strategy = _GatedStrategy()
    switches = dict.fromkeys(
        ("manage_contingent_orders", "manage_gtd_expiry", "manage_stop"), False
    )
    switches[switch] = True
    strategy.config = SimpleNamespace(**switches)

    with pytest.raises(StrategyHookUnsupported, match=switch):
        install_order_gate(strategy, _gate(_boundary(_Store([]))))


@pytest.mark.parametrize(
    ("attribute", "value"),
    [("emulation_trigger", "LAST_PRICE"), ("exec_algorithm_id", "TWAP-001")],
)
def test_an_order_nautilus_would_resubmit_itself_is_refused(attribute: str, value: str) -> None:
    """Both are routed away from the ordinary path and resubmitted from inside the
    engine, so the reservation taken here would stop describing what is working."""
    log: list[tuple] = []
    refusals: list[OrderRefusal] = []
    gate = _gate(_boundary(_Store(log)), refusals)

    gate.submit_order(
        _Downstream(log).submit_order,
        _order("routed-away", **{attribute: value}),
    )

    assert log == [], "the order was reserved or submitted despite being routed away"
    assert [refusal.reason_code for refusal in refusals] == [
        "custos_runner_order_would_bypass_the_gate"
    ]


def test_market_exit_is_refused_because_nautilus_performs_it_itself() -> None:
    log: list[tuple] = []
    refusals: list[OrderRefusal] = []
    strategy = _GatedStrategy()
    install_order_gate(strategy, _gate(_boundary(_Store(log)), refusals))

    strategy.market_exit()

    assert strategy.submitted == [], "the exit ran, and everything it submits skips the gate"
    assert [refusal.reason_code for refusal in refusals] == [
        "custos_runner_market_exit_bypasses_the_gate"
    ]


def test_an_installed_gate_reserves_before_the_strategys_own_submit() -> None:
    """End to end through the installed hook rather than through the gate directly:
    what the strategy calls is what a real strategy calls."""
    log: list[tuple] = []
    strategy = _GatedStrategy()
    install_order_gate(strategy, _gate(_boundary(_Store(log))))

    order = _order("through-the-hook")
    strategy.submit_order(order)

    assert [entry[0] for entry in log] == ["reserve"]
    assert strategy.submitted == [order]


def test_a_refusal_that_cannot_be_reported_does_not_let_the_order_out() -> None:
    """Reporting is how a refusal becomes visible, but it is not what enforces it.

    If the fact sink throws, the exposure still has to stay contained -- losing the
    record is bad, losing the containment because the record failed would be worse.
    """
    log: list[tuple] = []
    store = _Store(log)
    store.reject_reservation = True

    def _sink_that_fails(_refusal: OrderRefusal) -> None:
        raise RuntimeError("fact stream unavailable")

    gate = RunnerSafetyOrderGate(
        boundary=_boundary(store),
        client_order_id_len_limit=BINANCE_CLIENT_ORDER_ID_LEN_LIMIT,
        on_refusal=_sink_that_fails,
    )

    gate.submit_order(_Downstream(log).submit_order, _order("unreportable"))

    assert [entry[0] for entry in log] == ["reserve"], "the order was submitted anyway"


# ---------------------------------------------------------------------------
# Money path: a price of zero is a broken price, not a cheap order
# ---------------------------------------------------------------------------


class _CacheWithPrice:
    def __init__(self, price) -> None:
        self._price = price

    def instrument(self, _instrument_id):
        # Native-typed like the real one, for the reason the Instrument double above
        # spells out: a forgiving stand-in is what let a Decimal reach notional_value.
        return SimpleNamespace(
            make_qty=lambda value: _NativeQuantity(Decimal(str(value))),
            make_price=lambda value: _NativePrice(Decimal(str(value))),
            notional_value=lambda quantity, price: price.value * 2,
        )

    def price(self, _instrument_id, _price_type):
        return self._price

    def order(self, _client_order_id):
        return None


def _priced_order(price):
    return SimpleNamespace(
        client_order_id="O-1",
        instrument_id="BTCUSDT-PERP.BINANCE",
        quantity="2",
        price=price,
        is_quote_quantity=False,
        is_reduce_only=False,
    )


def test_a_zero_price_is_refused_rather_than_valued_at_nothing() -> None:
    """A zero notional reserves nothing and passes every cap there is.

    The old chain used ``or``, which treats zero as absent and falls through to the
    next source -- valuing the order off a price the venue is not using, and doing
    it silently.
    """
    semantics = NautilusCachedOrderSemantics(_CacheWithPrice(price="0"))

    with pytest.raises(RuntimeError, match="must be a positive decimal"):
        semantics.order_notional(_priced_order("0"))


def test_a_real_price_is_valued_normally() -> None:
    semantics = NautilusCachedOrderSemantics(_CacheWithPrice(price="100"))

    assert semantics.order_notional(_priced_order("50")) == Decimal("100")


def test_a_market_order_falls_through_to_the_mid_price() -> None:
    """A market order genuinely has neither price nor trigger_price in 2.0, so the
    fall-through is the real path rather than defensive padding."""
    semantics = NautilusCachedOrderSemantics(_CacheWithPrice(price="30"))
    market = SimpleNamespace(
        client_order_id="O-2",
        instrument_id="BTCUSDT-PERP.BINANCE",
        quantity="1",
        is_quote_quantity=False,
        is_reduce_only=False,
    )

    assert semantics.order_notional(market) == Decimal("60")


def test_a_zero_mid_price_is_refused_too() -> None:
    semantics = NautilusCachedOrderSemantics(_CacheWithPrice(price="0"))
    market = SimpleNamespace(
        client_order_id="O-3",
        instrument_id="BTCUSDT-PERP.BINANCE",
        quantity="1",
        is_quote_quantity=False,
        is_reduce_only=False,
    )

    with pytest.raises(RuntimeError, match="must be a positive decimal"):
        semantics.order_notional(market)


def test_a_venue_with_no_measured_id_cap_refuses_nothing_on_length() -> None:
    """A cap carried over from another exchange would be a claim nobody measured.

    SoDEX declares none, so the guard stands down there rather than applying Binance's
    36. What is lost is the local refusal: an over-long id would be refused by that
    venue instead, one round trip later. What is not risked is this runner vouching
    for a number it has never put to the venue.
    """
    log: list[tuple] = []
    refusals: list[OrderRefusal] = []
    gate = _gate(_boundary(_Store(log)), refusals, client_order_id_len_limit=None)
    over_long = "O-20260730-044937-dcb00e520b45569e83b0-000-2"

    gate.submit_order(_Downstream(log).submit_order, _order(over_long))

    assert [refusal.reason_code for refusal in refusals] == []
    assert ("submit", over_long) in log


def test_fill_leaves_quantity_reads_the_order_the_engine_has_already_updated() -> None:
    """The engine applies the fill to the cached order before it publishes the event."""

    class Cache:
        @staticmethod
        def order(client_order_id):
            assert client_order_id == "order-9"
            return SimpleNamespace(leaves_qty="0.0030")

    semantics = NautilusCachedOrderSemantics(Cache())
    event = SimpleNamespace(client_order_id="order-9")

    assert semantics.fill_leaves_quantity(event) == Decimal("0.0030")


def test_an_order_missing_from_the_cache_reports_an_unknown_remainder() -> None:
    """None is not zero: it means the store must fall back to releasing by notional."""

    class Cache:
        @staticmethod
        def order(_client_order_id):
            return None

    semantics = NautilusCachedOrderSemantics(Cache())

    assert semantics.fill_leaves_quantity(SimpleNamespace(client_order_id="gone")) is None


class _CacheWithLastTradeOnly(_CacheWithPrice):
    """A spot venue with trades but no mark price and no book (SoDEX spot)."""

    def price(self, _instrument_id, price_type):
        return self._price if price_type == PriceType.LAST else None


def _market_order(client_order_id: str):
    return SimpleNamespace(
        client_order_id=client_order_id,
        instrument_id="vBTC_vUSDC.SODEX_SPOT",
        quantity="1",
        is_quote_quantity=False,
        is_reduce_only=False,
    )


def test_a_market_order_on_a_venue_without_mark_or_book_is_valued_at_its_last_trade() -> None:
    """Without the last trade a market order there has no price at all and is refused."""
    semantics = NautilusCachedOrderSemantics(_CacheWithLastTradeOnly(price="30"))

    assert semantics.order_notional(_market_order("O-4")) == Decimal("60")


def test_a_market_order_with_no_price_of_any_kind_is_still_refused() -> None:
    semantics = NautilusCachedOrderSemantics(_CacheWithLastTradeOnly(price=None))

    with pytest.raises(RuntimeError, match="no reliable price"):
        semantics.order_notional(_market_order("O-5"))


class _PricedSemantics(NautilusCachedOrderSemantics):
    """The real risk judgement over a cached position; a flat notional, as no
    instrument is loaded to price an order that adds exposure."""

    def order_notional(self, order) -> Decimal:
        return Decimal("25")


def _long_cache(position_quantity: str):
    """One long, and the orders submitted against it, keyed by client order id."""
    position = SimpleNamespace(
        is_closed=False,
        is_long=True,
        is_short=False,
        quantity=Decimal(position_quantity),
        strategy_id="STRATEGY-001",
    )
    orders: dict = {}
    return SimpleNamespace(
        positions_open=lambda **_kwargs: [position],
        orders_by_id=orders,
        orders=lambda **_kwargs: list(orders.values()),
        order=lambda client_order_id: orders.get(str(client_order_id)),
    )


def _long_boundary(cache, store: _Store) -> RunnerReservationBoundary:
    return RunnerReservationBoundary(
        store=store,
        runtime_id=DEPLOYMENT_INSTANCE_ID,
        policy_id=POLICY_ID,
        fallback_breaker=_breaker(),
        trading_mode="testnet",
        semantics=_PricedSemantics(cache),
    )


def _gated_long(*, position_quantity: str = "1"):
    """A gate in front of a strategy holding one long; returns submit and the boundary."""
    boundary = _long_boundary(_long_cache(position_quantity), _Store([]))
    gate = _gate(boundary, client_order_id_len_limit=None)
    downstream = _Downstream([])
    return (lambda order: gate.submit_order(downstream.submit_order, order)), boundary


def _plain_sell(client_order_id: str, *, quantity: str, side: str = "OrderSide.SELL"):
    return SimpleNamespace(
        client_order_id=client_order_id,
        strategy_id="STRATEGY-001",
        instrument_id="BTCUSDT-PERP.BINANCE",
        side=side,
        quantity=Decimal(quantity),
        leaves_qty=Decimal(quantity),
        filled_qty=Decimal(0),
        is_closed=False,
        is_pending_update=False,
        is_quote_quantity=False,
        is_reduce_only=False,
        emulation_trigger=None,
        exec_algorithm_id=None,
    )


class OrderInitialized:
    """Named as nautilus names it: the bridges dispatch on the type name."""

    def __init__(self, order) -> None:
        self.values = {
            "event_id": str(UUID(int=abs(hash(order.client_order_id)) % (1 << 120))),
            "client_order_id": order.client_order_id,
            "instrument_id": order.instrument_id,
            "order_side": order.side.rpartition(".")[2],
            "order_type": "MARKET",
            "quantity": str(order.quantity),
            "reduce_only": order.is_reduce_only,
            "ts_event": 1_786_586_400_000_000_000,
        }

    @staticmethod
    def to_dict(event) -> dict:
        return dict(event.values)


class _PublishingStrategy(_GatedStrategy):
    """Submitting caches the order and then publishes its initialization, in the order
    nautilus does both inside submit."""

    def __init__(self, cache) -> None:
        super().__init__()
        self._cache = cache

    def submit_order(self, order, *_args, **_kwargs) -> None:
        self.submitted.append(order)
        self._cache.orders_by_id[order.client_order_id] = order
        self.on_order_event(OrderInitialized(order))

    def on_order_event(self, event) -> None: ...

    def on_position_event(self, event) -> None: ...


class _RecordingFactEmitter:
    def __init__(self) -> None:
        self.signals: list[dict] = []

    def remember_order(self, **_attribution) -> None: ...

    def recall_orders(self, _deployment_instance_id) -> dict:
        return {}

    def forget_order(self, **_identity) -> None: ...

    def release_order(self, **_identity) -> None: ...

    def prune_released_orders(self, **_scope) -> tuple[str, ...]:
        return ()

    def emit_strategy_signal_sync(self, _authority, **signal):
        self.signals.append(signal)
        return signal["fact_id"]

    def emit_sync(self, _authority, facts):
        return tuple(facts)


def test_the_neutral_kernel_and_fact_bridge_agree_on_reduction() -> None:
    """Whatever the gate let out without reserving, the signed fact calls a reduction.

    The two answer one question, and the host wires the fact to the gate's answer
    rather than to a second judgement of its own; asked twice, the answers drift
    apart exactly where the claims of earlier exits matter.
    """
    from custos.core.runner_fact_producer import RunnerFactEventBridge
    from custos.engines.nautilus.strategy_event_forwarding import StrategyEventForwarder
    from tests.test_strategy_signal_bridge import _deployment

    emitter = _RecordingFactEmitter()
    cache = _long_cache("1")
    store = _Store([])
    strategy = _PublishingStrategy(cache)
    boundary = _long_boundary(cache, store)
    # Exercise shared reduction semantics without inventing an acknowledged
    # platform opening. Signed host admission is covered separately.
    forwarder = StrategyEventForwarder(
        deployment_instance_id=str(DEPLOYMENT_INSTANCE_ID),
        on_sink_failure=lambda *_args: pytest.fail("event sink failed"),
    )
    bridge = RunnerFactEventBridge(
        emitter=emitter,
        deployment=_deployment(),
        order_reduces_exposure=boundary.judged_risk_reducing,
    )
    boundary.bootstrap(forwarder)
    bridge.bootstrap(forwarder)
    forwarder.install(strategy)
    install_recorded_order_gate(
        strategy,
        cache=cache,
        boundary=boundary,
        recorder=bridge,
        on_recording_failure=lambda *_args: pytest.fail("refusal recording failed"),
        client_order_id_len_limit=None,
        account_model="margin",
        venue=None,
    )
    orders = [
        _plain_sell("exit-part", quantity="0.4"),
        _plain_sell("exit-rest", quantity="0.6"),
        _plain_sell("past-the-position", quantity="0.1"),
        _plain_sell("add-to-long", quantity="1", side="OrderSide.BUY"),
    ]

    for order in orders:
        strategy.submit_order(order)

    directions = {signal["client_order_id"]: signal["direction"] for signal in emitter.signals}
    reserved = {
        order.client_order_id: order.client_order_id in store.reservations for order in orders
    }
    assert directions == {
        "exit-part": "flat",
        "exit-rest": "flat",
        "past-the-position": "short",
        "add-to-long": "long",
    }
    assert all(
        (directions[order_id] == "flat") == (not reserved[order_id]) for order_id in reserved
    )


# ---- what a reducing order may claim, while amendments are in flight ----------------------
#
# A released gate with room on its breaker, a long of six, and the production semantics
# over a cache double that holds what the cases rest. Amendment reports carry no request
# identity in NautilusTrader 2.0, so each case says which report arrives and when.

from tests import _retiring_order_gate as rog  # noqa: E402


class _Amending:
    def __init__(self, *, position: str = "6", frozen: bool = False) -> None:
        self.cache = rog.Cache(position=position)
        self.log: list[tuple] = []
        self.store = _Store(self.log)
        breaker = _breaker()
        if frozen:
            breaker.fail_closed("review_freeze")
        self.boundary = RunnerReservationBoundary(
            store=self.store,
            runtime_id=DEPLOYMENT_INSTANCE_ID,
            policy_id=POLICY_ID,
            fallback_breaker=breaker,
            trading_mode="testnet",
            semantics=NautilusCachedOrderSemantics(self.cache),
        )
        self.refusals: list[OrderRefusal] = []
        self.gate = RunnerSafetyOrderGate(
            boundary=self.boundary,
            client_order_id_len_limit=None,
            on_refusal=self.refusals.append,
        )
        self._events = 0

    def place(self, order) -> bool:
        return self.gate.submit_order(lambda sent, *_a, **_k: self.cache.rest(sent), order)

    def event_id(self) -> str:
        self._events += 1
        return f"event-{self._events}"

    def amend(
        self, client_order_id, *, during=(), raises=None, pending=True, cache_pending=None, **fields
    ):
        """Amend through the gate. ``during`` runs inside the call, as reports do.

        ``pending`` delivers ``OrderPendingUpdate`` inside the call; the cache shows the
        order pending as well unless ``cache_pending`` says otherwise."""
        cache_pending = pending if cache_pending is None else cache_pending

        def modify(order_id, *_args, **_kwargs):
            resting = self.cache.order(order_id)
            resting.is_pending_update = cache_pending
            if pending:
                self.boundary.on_order_event(rog.OrderPendingUpdate(str(order_id), self.event_id()))
            for step in during:
                step()
            if raises is not None:
                raise raises

        return self.gate.modify_order(modify, client_order_id, **fields)

    def report(self, event) -> None:
        self.boundary.on_order_event(event)

    def claim(self, client_order_id) -> Decimal | None:
        entry = self.boundary._unsettled_reductions.get(client_order_id)  # noqa: SLF001
        return None if entry is None else entry[1]

    def reduces(self, quantity: str) -> bool:
        draft = rog.order("draft", quantity=quantity)
        return self.boundary._semantics.order_is_risk_reducing(  # noqa: SLF001
            draft, self.boundary.reduction_claims(rog.INSTRUMENT)
        )

    def pending(self, client_order_id) -> bool:
        return client_order_id in self.boundary._pending_modifications  # noqa: SLF001


def _quantity(value: str) -> Decimal:
    return Decimal(value)


@pytest.mark.parametrize("answer", ["rejected", "updated"])
def test_a_shrinking_amendment_keeps_its_room_until_the_venue_answers(answer) -> None:
    run = _Amending()
    assert run.place(rog.order("close", quantity="6"))
    run.amend("close", quantity=_quantity("2"))
    assert run.pending("close")
    assert run.claim("close") == Decimal("6")
    assert run.reduces("4") is False, "the venue may still fill all six"
    if answer == "rejected":
        run.report(rog.OrderModifyRejected("close", run.event_id()))
        assert run.claim("close") == Decimal("6")
        assert run.reduces("4") is False
    else:
        run.report(rog.updated(run.cache, "close", run.event_id(), quantity="2"))
        assert run.claim("close") == Decimal("2")
        assert run.reduces("4") is True
    assert not run.pending("close")


@pytest.mark.parametrize("fill_first", [True, False])
@pytest.mark.parametrize(("answer", "remaining"), [("updated", "2"), ("rejected", "4")])
def test_a_fill_during_or_before_an_amendment_is_never_added_back(
    fill_first, answer, remaining
) -> None:
    run = _Amending()
    assert run.place(rog.order("close", quantity="6"))
    if fill_first:
        run.report(rog.filled(run.cache, "close", run.event_id(), "2"))
    run.amend("close", quantity=_quantity("4"))
    if not fill_first:
        run.report(rog.filled(run.cache, "close", run.event_id(), "2"))
    if answer == "updated":
        run.report(rog.updated(run.cache, "close", run.event_id(), quantity="4"))
    else:
        run.report(rog.OrderModifyRejected("close", run.event_id()))
    assert run.claim("close") == Decimal(remaining)
    # Whichever way it filled, nothing sells past the position: what is held and what
    # may still fill agree.
    held = run.cache.positions_open(instrument_id=rog.INSTRUMENT)[0].quantity
    assert held - run.claim("close") >= 0


def test_a_growing_amendment_counts_at_its_larger_size_at_once() -> None:
    run = _Amending()
    assert run.place(rog.order("close", quantity="4"))
    run.amend("close", quantity=_quantity("6"))
    assert run.claim("close") == Decimal("6")
    assert run.reduces("2") is False


def test_a_report_that_could_be_another_requests_answer_is_not_attributed() -> None:
    run = _Amending()
    assert run.place(rog.order("close", quantity="6"))
    run.amend("close", quantity=_quantity("4"))
    run.report(rog.updated(run.cache, "close", "a", quantity="4"))
    run.amend("close", quantity=_quantity("6"))
    run.report(rog.updated(run.cache, "close", "c", quantity="6"))
    run.amend("close", quantity=_quantity("4"))
    token = run.boundary._pending_modifications["close"].modification.token  # noqa: SLF001
    # The first answer again, repackaged under another event id.
    run.report(rog.updated(run.cache, "close", "a-again", quantity="4", apply=False))
    run.report(rog.updated(run.cache, "close", "c", quantity="4", apply=False))
    reconciled = rog.updated(run.cache, "close", "rec", quantity="4", apply=False)
    reconciled.reconciliation = True
    run.report(reconciled)
    assert run.pending("close")
    assert run.boundary._pending_modifications["close"].modification.token == token  # noqa: SLF001
    assert run.claim("close") == Decimal("6")
    assert run.reduces("2") is False


def test_a_refusal_after_an_earlier_refusal_is_not_attributed() -> None:
    run = _Amending()
    assert run.place(rog.order("close", quantity="6"))
    run.amend("close", quantity=_quantity("4"))
    run.cache.order("close").is_pending_update = False
    run.report(rog.OrderModifyRejected("close", "first"))
    assert not run.pending("close")
    run.amend("close", quantity=_quantity("5"))
    run.report(rog.OrderModifyRejected("close", "second"))
    assert run.pending("close"), "the second refusal may be the first one, delivered again"


def test_reports_after_the_order_ended_are_ignored() -> None:
    run = _Amending()
    assert run.place(rog.order("close", quantity="6"))
    run.amend("close", quantity=_quantity("4"))
    run.cache.order("close").is_closed = True
    run.report(rog.OrderCanceled("close", "cancel"))
    assert not run.pending("close") and run.claim("close") is None
    run.report(rog.updated(run.cache, "close", "late", quantity="4", apply=False))
    assert not run.pending("close") and run.claim("close") is None


@pytest.mark.parametrize("report", ["updated", "rejected", "terminal"])
def test_an_answer_inside_the_call_settles_the_amendment_once(report) -> None:
    run = _Amending()
    assert run.place(rog.order("close", quantity="6"))

    def answer():
        if report == "updated":
            run.report(rog.updated(run.cache, "close", "sync", quantity="2"))
        elif report == "rejected":
            run.cache.order("close").is_pending_update = False
            run.report(rog.OrderModifyRejected("close", "sync"))
        else:
            run.cache.order("close").is_closed = True
            run.report(rog.OrderCanceled("close", "sync"))

    run.amend("close", quantity=_quantity("2"), during=(answer,))
    assert not run.pending("close")
    assert run.claim("close") == {"updated": Decimal("2"), "rejected": Decimal("6")}.get(report)
    assert [entry[0] for entry in run.log] == []


def test_an_amendment_seen_pending_only_stays_pending() -> None:
    run = _Amending()
    assert run.place(rog.order("close", quantity="6"))
    run.amend("close", quantity=_quantity("2"))
    assert run.pending("close") and run.claim("close") == Decimal("6")


def test_an_amendment_that_never_left_is_undone_and_does_not_block_the_next() -> None:
    run = _Amending()
    assert run.place(rog.order("close", quantity="6"))
    # The strategy refused the change itself, or it matched what rests: no event.
    run.amend("close", quantity=_quantity("2"), pending=False)
    assert not run.pending("close")
    assert run.claim("close") == Decimal("6")
    run.amend("close", quantity=_quantity("3"))
    assert run.pending("close")
    assert [item.reason_code for item in run.refusals] == []


def test_an_unreadable_cache_after_the_call_keeps_the_larger_outcome(monkeypatch) -> None:
    run = _Amending()
    assert run.place(rog.order("close", quantity="6"))

    def unreadable():
        def broken(_client_order_id):
            raise RuntimeError("cache unavailable")

        monkeypatch.setattr(run.cache, "order", broken)

    run.amend("close", quantity=_quantity("2"), pending=False, during=(unreadable,))
    monkeypatch.undo()
    assert run.pending("close") and run.claim("close") == Decimal("6")


def test_an_unanswered_amendment_still_lets_the_order_be_cancelled() -> None:
    run = _Amending()
    assert run.place(rog.order("close", quantity="6"))
    run.amend("close", quantity=_quantity("2"))
    cancelled: list = []
    run.gate.cancel(cancelled.append, "close")
    assert cancelled == ["close"]
    run.amend("close", quantity=_quantity("3"))
    assert [item.reason_code for item in run.refusals] == ["order_modification_pending"]
    run.cache.order("close").is_closed = True
    run.report(rog.OrderCanceled("close", "cancel"))
    assert not run.pending("close")


@pytest.mark.parametrize("inside", [True, False])
def test_a_close_amended_into_risk_returns_its_notional_once_when_refused(inside) -> None:
    run = _Amending()
    assert run.place(rog.order("close", quantity="6", price="100", order_type="LIMIT"))

    def reject():
        run.cache.order("close").is_pending_update = False
        run.report(rog.OrderModifyRejected("close", "refused"))

    run.amend("close", quantity=_quantity("8"), during=(reject,) if inside else ())
    if not inside:
        reject()
    assert [entry[0] for entry in run.log] == ["reserve", "release"]
    assert run.claim("close") == Decimal("6")


def test_a_close_amended_into_risk_claims_its_larger_size_until_the_venue_answers() -> None:
    # A sale of four on a long of six, amended to eight: the amendment adds risk and
    # reserves notional, but until the venue answers the order may still sell eight.
    run = _Amending(position="6")
    assert run.place(rog.order("close", quantity="4", price="100", order_type="LIMIT"))
    run.amend("close", quantity=_quantity("8"))
    assert run.pending("close")
    assert run.reduces("2") is False, "eight may still sell, so a sale of two adds risk"
    run.boundary.fallback_breaker.fail_closed("review_freeze")
    sent: list = []
    assert run.gate.submit_order(sent.append, rog.order("more", quantity="2")) is False
    assert sent == []
    assert [item.reason_code for item in run.refusals] == ["custos_runner_fallback_breaker_frozen"]


def test_an_amended_entry_never_takes_room_from_the_closing_side() -> None:
    run = _Amending(position="6")
    assert run.place(rog.order("entry", side="BUY", quantity="1", price="100", order_type="LIMIT"))
    run.amend("entry", quantity=_quantity("3"))
    assert run.pending("entry")
    assert run.reduces("6") is True


def test_a_failure_after_the_venue_saw_the_amendment_keeps_the_larger_outcome() -> None:
    run = _Amending()
    assert run.place(rog.order("close", quantity="4"))
    with pytest.raises(OSError):
        run.amend("close", quantity=_quantity("6"), raises=OSError("result unknown"))
    assert run.pending("close") and run.claim("close") == Decimal("6")
    assert run.reduces("2") is False


def test_a_failure_after_an_answer_inside_the_call_does_not_undo_it_again() -> None:
    run = _Amending()
    assert run.place(rog.order("close", quantity="6"))

    def answer():
        run.report(rog.updated(run.cache, "close", "sync", quantity="2"))

    with pytest.raises(OSError):
        run.amend("close", quantity=_quantity("2"), during=(answer,), raises=OSError("late"))
    assert not run.pending("close") and run.claim("close") == Decimal("2")


def test_a_failure_with_no_sign_of_dispatch_is_undone() -> None:
    run = _Amending()
    assert run.place(rog.order("close", quantity="6"))
    with pytest.raises(OSError):
        run.amend("close", quantity=_quantity("2"), pending=False, raises=OSError("refused"))
    assert not run.pending("close") and run.claim("close") == Decimal("6")


def test_an_order_this_run_did_not_send_has_no_attributable_answer() -> None:
    run = _Amending()
    run.cache.rest(rog.order("recovered", quantity="6"))
    run.amend("recovered", quantity=_quantity("4"))
    run.report(rog.OrderModifyRejected("recovered", "old-refusal"))
    run.report(rog.updated(run.cache, "recovered", "same-value", quantity="4"))
    assert run.pending("recovered")
    assert run.claim("recovered") == Decimal("6")
    run.cache.order("recovered").is_closed = True
    run.report(rog.OrderCanceled("recovered", "cancel"))
    assert not run.pending("recovered")


def test_price_only_amendments_are_attributed_by_their_price_fields() -> None:
    run = _Amending()
    assert run.place(
        rog.order("stop", reduce_only=True, order_type="STOP_MARKET", trigger_price="90")
    )
    assert run.place(rog.order("limit", quantity="1", order_type="LIMIT", price="120"))
    for index, trigger in enumerate(("89", "88", "87")):
        run.amend("stop", trigger_price=_quantity(trigger))
        run.report(rog.updated(run.cache, "stop", f"stop-{index}", quantity="6", trigger=trigger))
        assert not run.pending("stop")
    for index, price in enumerate(("121", "122", "123")):
        run.amend("limit", price=_quantity(price))
        run.report(rog.updated(run.cache, "limit", f"limit-{index}", quantity="1", price=price))
        assert not run.pending("limit")
    claimed = run.claim("stop")
    run.amend("stop", trigger_price=_quantity("89"))
    run.report(rog.updated(run.cache, "stop", "stop-back", quantity="6", trigger="89"))
    assert run.pending("stop"), "the same values as an earlier request cannot be told apart"
    assert run.claim("stop") == claimed


def test_an_amendment_that_never_left_is_no_history_for_the_next() -> None:
    run = _Amending()
    assert run.place(rog.order("close", quantity="6"))
    run.amend("close", quantity=_quantity("6"), pending=False)
    assert not run.pending("close")
    run.amend("close", quantity=_quantity("2"))
    run.report(rog.OrderModifyRejected("close", "refused"))
    assert not run.pending("close")


def test_an_amendment_made_from_inside_an_earlier_ones_answer_survives_it() -> None:
    run = _Amending()
    assert run.place(rog.order("close", quantity="6"))

    def answer_then_amend_again():
        run.report(rog.updated(run.cache, "close", "first", quantity="4"))
        run.amend("close", quantity=_quantity("3"))

    run.amend("close", quantity=_quantity("4"), during=(answer_then_amend_again,))
    assert run.pending("close")
    assert run.claim("close") == Decimal("4")


def test_a_pending_event_inside_the_call_is_enough_to_keep_the_amendment_pending() -> None:
    run = _Amending()
    assert run.place(rog.order("close", quantity="6"))
    run.amend("close", quantity=_quantity("2"), cache_pending=False)
    assert run.pending("close") and run.claim("close") == Decimal("6")


def test_a_failure_after_a_pending_event_keeps_the_amendment_pending() -> None:
    run = _Amending()
    assert run.place(rog.order("close", quantity="4"))
    with pytest.raises(OSError):
        run.amend("close", quantity=_quantity("6"), cache_pending=False, raises=OSError("unknown"))
    assert run.pending("close") and run.claim("close") == Decimal("6")


def test_an_earlier_call_never_settles_a_later_amendment_it_did_not_make(monkeypatch) -> None:
    run = _Amending()
    assert run.place(rog.order("close", quantity="6"))

    def answer_then_amend_unreadably():
        run.report(rog.updated(run.cache, "close", "first", quantity="4"))
        original = run.cache.order

        def unreadable(_client_order_id):
            raise RuntimeError("cache unavailable")

        def amend_later():
            monkeypatch.setattr(run.cache, "order", unreadable)

        # The later amendment is judged pending because its cache read fails.
        run.amend("close", quantity=_quantity("3"), pending=False, during=(amend_later,))
        monkeypatch.setattr(run.cache, "order", original)

    run.amend("close", quantity=_quantity("4"), during=(answer_then_amend_unreadably,))
    assert run.pending("close"), "the first call's end must leave the second registration"


def test_a_reconciliation_report_is_never_an_answer() -> None:
    run = _Amending()
    assert run.place(rog.order("close", quantity="6"))
    run.amend("close", quantity=_quantity("2"))
    run.report(rog.updated(run.cache, "close", "reconciled", quantity="2", reconciliation=True))
    assert run.pending("close") and run.claim("close") == Decimal("6")


def test_a_report_with_another_trigger_is_not_this_amendments_answer() -> None:
    run = _Amending()
    assert run.place(
        rog.order("stop", reduce_only=True, order_type="STOP_MARKET", trigger_price="90")
    )
    run.amend("stop", trigger_price=_quantity("89"))
    run.report(rog.updated(run.cache, "stop", "stale", quantity="6", trigger="90", apply=False))
    assert run.pending("stop")
    run.report(rog.updated(run.cache, "stop", "answer", quantity="6", trigger="89"))
    assert not run.pending("stop")


def test_a_small_quote_sized_close_is_never_subtracted_as_base() -> None:
    run = _Amending()
    run.cache.rest(rog.order("quote-close", quantity="1", quote=True, reduce_only=True))
    assert run.reduces("1") is False


# ---- the room plain closes may claim -----------------------------------------------------


def test_a_reduce_only_close_overtaking_an_accepted_plain_close_is_recorded_as_it_ends() -> None:
    """The window this design keeps: both are admitted, and the order they fill in decides."""
    run = _Amending()
    assert run.place(rog.order("plain", quantity="6"))
    assert run.place(rog.order("stop", quantity="6", reduce_only=True, order_type="STOP_MARKET"))
    run.report(rog.filled(run.cache, "stop", "stop-fill", "6"))
    position = run.cache.positions_open(instrument_id=rog.INSTRUMENT)[0]
    assert position.quantity == Decimal("0")
    assert run.claim("plain") == Decimal("6"), "the plain close may still fill and open short"


@pytest.mark.parametrize(
    ("resting", "quantity", "reduces"),
    [
        ((), "6", True),
        ((("stop", "6", "0"),), "6", False),
        ((("part-filled", "6", "2"),), "2", True),
        ((("half-a", "3", "0"), ("half-b", "3", "0")), "1", False),
    ],
)
def test_resting_orders_on_the_closing_side_count_against_the_room(
    resting, quantity, reduces
) -> None:
    run = _Amending()
    for client_order_id, size, done in resting:
        # Counted by what is left of it: six with two filled holds four of the six.
        run.cache.rest(rog.order(client_order_id, quantity=size, filled=done))
    assert run.reduces(quantity) is reduces


def test_a_recovered_close_counts_and_a_recovered_quote_close_makes_room_unprovable() -> None:
    run = _Amending()
    recovered = run.cache.rest(rog.order("recovered", quantity="4"))
    recovered.strategy_id = "EXTERNAL"
    assert run.reduces("2") is True and run.reduces("3") is False
    run.cache.rest(rog.order("recovered-quote", quantity="10", quote=True, reduce_only=True))
    assert run.reduces("1") is False


def test_a_quote_sized_reduce_only_close_in_flight_makes_room_unprovable() -> None:
    run = _Amending()
    assert run.place(rog.order("quote-close", quantity="50", quote=True, reduce_only=True))
    assert run.reduces("1") is False
    assert run.place(rog.order("base-close", quantity="1")) is True, "admitted, but reserved"
    assert run.log and run.log[-1][0] == "reserve"


def test_an_amendment_this_boundary_did_not_register_makes_room_unprovable() -> None:
    run = _Amending()
    unregistered = run.cache.rest(rog.order("elsewhere", quantity="1", price="120"))
    unregistered.is_pending_update = True
    assert run.reduces("1") is False


def test_a_released_plain_close_beyond_the_single_order_limit_is_refused_and_not_resent() -> None:
    run = _Amending()
    run.store.reject_reservation = True
    run.cache.rest(rog.order("stop", reduce_only=True, order_type="STOP_MARKET"))
    sent: list = []
    assert run.gate.submit_order(sent.append, rog.order("plain", quantity="6")) is False
    assert sent == []
    assert [item.reason_code for item in run.refusals] == ["custos_runner_notional_policy_rejected"]


def test_a_frozen_breaker_refuses_the_plain_close_a_resting_stop_leaves_no_room_for() -> None:
    run = _Amending(frozen=True)
    run.cache.rest(rog.order("stop", reduce_only=True, order_type="STOP_MARKET"))
    sent: list = []
    assert run.gate.submit_order(sent.append, rog.order("plain", quantity="6")) is False
    assert run.gate.submit_order(sent.append, rog.order("stop-2", reduce_only=True))
    assert [item.client_order_id for item in sent] == ["stop-2"]
    assert [item.reason_code for item in run.refusals] == ["custos_runner_fallback_breaker_frozen"]


def test_with_room_a_released_plain_close_reserves_nothing() -> None:
    run = _Amending()
    sent: list = []
    assert run.gate.submit_order(sent.append, rog.order("plain", quantity="6"))
    assert run.log == []
