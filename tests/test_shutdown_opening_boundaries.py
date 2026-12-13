"""P10 U10: closing an engine, observing a flat account and opening are separate facts.

Minimums and quotes below are synthetic inputs. No venue rule is inferred from them.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from time import time_ns
from types import SimpleNamespace
from uuid import UUID

import pytest
from structlog.testing import capture_logs

from custos.core.opening_inventory_contract import normalize_opening_inventory
from custos.core.runner_fact import RunnerFactContractError, stop_boundary_terminal_valuation
from custos.engines.nautilus import host as nautilus_host
from custos.engines.nautilus.cex_recovery import CexRecoveryError, CexRecoveryScope, _require_flat
from custos.engines.nautilus.opening_inventory_fact import opening_inventory_observation
from tests.engines.nautilus.test_binance_ledger_economic_rows import _source
from tests.fixtures.fake_live_node import FakeLiveNodeType
from tests.test_nt_trading_node_host import _spec
from tests.test_opening_inventory_contract import _zero_cash_candidate
from tests.test_portfolio_dust import (
    _Account,
    _deploy_into,
    _DustyCache,
    _Portfolio,
    _Position,
    _Runtime,
)
from tests.test_sodex_opening_inventory import collect_payloads, populated_payloads
from tests.test_strategy_signal_bridge import _authority

AT = datetime(2026, 12, 7, tzinfo=UTC)


def perpetual_runtime(price: str, *, short: bool) -> _Runtime:
    from nautilus_trader.model import (
        CryptoPerpetual,
        Currency,
        InstrumentId,
        Money,
        Price,
        Quantity,
        Symbol,
    )

    instrument = CryptoPerpetual(
        InstrumentId.from_str("BTCUSDT-PERP.BINANCE"),
        Symbol("BTCUSDT"),
        Currency.from_str("BTC"),
        Currency.from_str("USDT"),
        Currency.from_str("USDT"),
        False,
        2,
        3,
        Price.from_str("0.01"),
        Quantity.from_str("0.001"),
        0,
        0,
        min_quantity=Quantity.from_str("0.001"),
        min_notional=Money.from_str("100 USDT"),
    )
    position = _Position(str(instrument.id), "0.001")
    position.instrument_id = instrument.id
    position.quantity = Quantity.from_str("0.001")
    position.settlement_currency = "USDT"
    position.is_short = short
    position.is_long = not short
    balances = {"USDT": "1000"}
    cache = _DustyCache(
        pairs=(),
        positions=[position],
        account=_Account("MARGIN", balances),
        prices={str(instrument.id): price},
    )
    cache.instrument_ids = lambda: [instrument.id]
    cache.instrument = lambda key: instrument if key == instrument.id else None
    mark = SimpleNamespace(value=Price.from_str(price), ts_event=time_ns())
    cache.mark_price = lambda key: mark
    return _Runtime(cache, _Portfolio(cache, balances))


async def observed_account(
    monkeypatch, quantity: str, conditional: bool = False, ordinary: bool = False
):
    source = _source()
    rows = [{"symbol": "BTCUSDT", "positionSide": "BOTH", "positionAmt": quantity}]
    requests = []

    def read(path, query):
        requests.append(path)
        if path.endswith("/account"):
            return {"positions": rows}
        assert query["symbol"] == "BTCUSDT"
        if path.endswith("/positionRisk"):
            return rows
        if path.endswith("/openAlgoOrders"):
            return [{"symbol": "BTCUSDT"}] if conditional else []
        assert path.endswith("/openOrders")
        return [{"symbol": "BTCUSDT"}] if ordinary else []

    monkeypatch.setattr(type(source), "_signed_get", staticmethod(read))
    monkeypatch.setattr(type(source), "_server_time_ms", lambda self: int(AT.timestamp() * 1000))
    observed = await source.observe_recovery_flat(connector="binance_perpetual", pair="BTC-USDT")
    assert requests.count("/fapi/v3/positionRisk") == requests.count("/fapi/v3/account") == 2
    return observed


def require_flat(observed):
    scope = CexRecoveryScope("binance_perpetual", "testnet", "BTC-USDT", "d" * 64)
    _require_flat(observed, scope, AT, timedelta(seconds=5))


@pytest.mark.parametrize("position_policy", ["flatten", "preserve"])
@pytest.mark.parametrize("short", [False, True])
async def test_shutdown_confirmation_is_not_venue_flat_evidence(
    monkeypatch, short, position_policy
):
    """The cache can count a whole step as dust when its notional is below the minimum."""
    monkeypatch.setattr(nautilus_host, "LiveNode", FakeLiveNodeType)
    host = nautilus_host.NtTradingNodeHost()
    host._shutdown_poll_secs = 0
    runtime = perpetual_runtime("80000.00", short=short)
    strategy, instance = await _deploy_into(host, "p10-perp-residue", runtime)
    portfolio = host._active_nodes[instance].portfolio
    portfolio.equity = runtime.portfolio.equity
    portfolio.missing_price_instruments = runtime.portfolio.missing_price_instruments
    host._shutdown_policies[instance] = nautilus_host._ShutdownPolicy(
        position_policy=position_policy, confirmation_timeout_secs=1.0
    )
    with capture_logs() as events:
        boundary = await host.stop_at_boundary(instance)

    assert boundary.reaped and boundary.stopped_gracefully and not host.attached(instance)
    assert f"nt_shutdown_{position_policy}_confirmed" in [event["event"] for event in events]
    assert strategy.prepared == [position_policy]
    assert strategy.closed == []
    [residue] = host.stop_dust(instance)
    assert residue["reason"] == "notional"
    assert Decimal(residue["quantity"]) == Decimal("0.001")
    assert boundary.valuation is not None
    [position] = boundary.valuation.open_positions
    assert position["instrument"] == "BTCUSDT-PERP.BINANCE"
    expected = "-0.001" if short else "0.001"
    assert Decimal(position["quantity"]) == Decimal(expected)
    spec = _spec("p10-perp-residue", trading_mode="testnet")
    assert instance == spec["deployment_instance_id"]
    terminal = stop_boundary_terminal_valuation(
        authority=replace(
            _authority(),
            deployment_instance_id=UUID(instance),
            deployment_spec_id=UUID(spec["deployment_spec_id"]),
            deployment_spec_digest=spec["deployment_spec_digest"],
            generation=2,
        ),
        issuer_key_id="p10-test",
        command_fingerprint="b" * 64,
        closes_generation=1,
        account_scope={
            "venue": "BINANCE",
            "credential_scope_id": spec["credential_scope"]["scope_id"],
            "credential_scope_digest": spec["credential_scope"]["scope_digest"],
            "sub_account": None,
            "wallet_type": None,
        },
        valuation_source="venue_account",
        position_policy=position_policy,
        boundary=boundary,
        causes=boundary.stop_causes(),
        prior_equity={
            "event_id": str(UUID(int=9)),
            "seq": 1,
            "amount": "1000",
            "currency": "USDT",
            "observed_at": (boundary.stop_requested_at - timedelta(seconds=1)).isoformat(),
        },
    )
    if position_policy == "flatten":
        assert terminal["outcome"] == "valuation_unconfirmed"
        assert terminal["reason_code"] == "valuation_unreliable"
        assert terminal["equity"] is None and terminal["open_positions"] is None
    else:
        assert terminal["outcome"] == "confirmed"
        assert terminal["open_positions"] == [
            {
                "instrument": "BTCUSDT-PERP.BINANCE",
                "quantity": expected,
                "mark_price": "80000",
                "currency": "USDT",
            }
        ]
    observed = await observed_account(monkeypatch, expected)
    assert observed.open_positions == 1 and observed.open_orders == 0
    with pytest.raises(CexRecoveryError, match="fresh flat scope"):
        require_flat(observed)


async def test_containment_can_confirm_with_the_same_nonzero_perpetual_position(monkeypatch):
    monkeypatch.setattr(nautilus_host, "LiveNode", FakeLiveNodeType)
    host = nautilus_host.NtTradingNodeHost()
    host._shutdown_poll_secs = 0
    runtime = perpetual_runtime("80000.00", short=False)
    strategy, instance = await _deploy_into(host, "p10-containment", runtime)
    try:
        with capture_logs() as events:
            await host.flatten_positions(instance, "drawdown_breach")
        assert "nt_containment_confirmed" in [event["event"] for event in events]
        assert strategy.closed == []
        [remaining] = strategy.node.cache.positions_open()
        assert remaining.quantity.as_decimal() == Decimal("0.001")
        assert host.attached(instance)
    finally:
        await host.stop(instance)


async def test_exact_minimum_notional_is_still_a_position(monkeypatch):
    monkeypatch.setattr(nautilus_host, "LiveNode", FakeLiveNodeType)
    host = nautilus_host.NtTradingNodeHost()
    host._shutdown_poll_secs = 0
    runtime = perpetual_runtime("100000.00", short=False)
    strategy, instance = await _deploy_into(host, "p10-perp-minimum", runtime)
    host._shutdown_policies[instance] = nautilus_host._ShutdownPolicy(
        position_policy="flatten", confirmation_timeout_secs=1.0
    )
    await host.stop(instance)
    assert [str(key) for key in strategy.closed] == ["BTCUSDT-PERP.BINANCE"]
    assert host.stop_dust(instance) == []


@pytest.mark.parametrize("quantity", ["0.00000001", "-0.00000001", "0", "-0.000"])
async def test_independent_position_count_has_no_trade_size_tolerance(monkeypatch, quantity):
    observed = await observed_account(monkeypatch, quantity)
    if Decimal(quantity) == 0:
        assert observed.open_positions == 0
        require_flat(observed)
    else:
        assert observed.open_positions == 1
        with pytest.raises(CexRecoveryError, match="fresh flat scope"):
            require_flat(observed)


@pytest.mark.parametrize(("ordinary", "conditional"), [(True, False), (False, True), (True, True)])
async def test_zero_position_still_needs_no_open_orders(monkeypatch, ordinary, conditional):
    observed = await observed_account(monkeypatch, "0", conditional=conditional, ordinary=ordinary)
    assert observed.open_positions == 0 and observed.open_orders == int(ordinary) + int(conditional)
    with pytest.raises(CexRecoveryError, match="fresh flat scope"):
        require_flat(observed)


@pytest.mark.parametrize("quantity", ["0", "0.00000935"])
async def test_sodex_spot_inventory_keeps_substep_balance_without_claiming_completeness(
    monkeypatch, quantity
):
    payloads = populated_payloads()
    payloads["balances"]["balances"] = [
        {"coin": "USDC", "id": 1, "total": "100", "locked": "0"},
        {"coin": "vBTC", "id": 2, "total": quantity, "locked": "0"},
    ]
    payloads["orders"]["orders"] = []
    inventory, _ = await collect_payloads(monkeypatch, payloads, spot=True)
    authority = replace(
        _authority(),
        tenant_id="acme",
        runner_id=UUID(int=3),
        deployment_instance_id=UUID(int=1),
        deployment_spec_id=UUID(int=2),
        generation=1,
    )
    fact = opening_inventory_observation(authority, "sodex", inventory)
    balances = fact["observations"]["balances"]["rows"]
    assert len(balances) == 2
    assert balances[1]["raw_asset_code"].upper() == "VBTC"
    assert Decimal(balances[1]["total"]) == Decimal(quantity)
    assert fact["inventory_complete"] is False
    assert fact["equity_binding"]["status"] == "unproven"
    assert "pagination_unverified" in fact["reasons"]


@pytest.mark.parametrize("quantity", ["0", "0.00000935", "0.00000001"])
def test_native_cash_opening_checks_every_mapped_unit_even_below_one_order(quantity):
    # Only the native sandbox cash model can make this complete claim.
    inventory, _ = _zero_cash_candidate(
        _authority(),
        [
            {
                "raw_asset_id": None,
                "raw_asset_code": "BTC",
                "namespace": "native.currency",
                "native_currency": {"precision": 8, "currency_type": "CRYPTO", "iso4217": 0},
                "denomination": "BTC",
                "mapping_revision": "native_currency_codes_v1",
                "total": quantity,
                "locked": "0",
                "collateral": None,
                "available": quantity,
            }
        ],
    )
    if quantity == "0":
        assert normalize_opening_inventory(inventory, amount="0", currency="USDT")[
            "inventory_complete"
        ]
    else:
        with pytest.raises(RunnerFactContractError, match="nonzero assets in another denomination"):
            normalize_opening_inventory(inventory, amount="0", currency="USDT")
