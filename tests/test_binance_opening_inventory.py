"""One Binance USD-M account read twice around an exchange time."""

from __future__ import annotations

import copy
from uuid import UUID

import pytest

from custos.core.opening_inventory_contract import OpeningInventory
from custos.core.runner_fact import RunnerFactAuthority
from custos.engines.nautilus.binance_opening_inventory import (
    BinanceClockSkewError,
    BinanceInventoryScope,
    BinanceOpeningInventoryCollector,
)

T0_MS = 1_798_076_071_194
UID = 34_567_890


def authority(mode="testnet"):
    return RunnerFactAuthority(
        tenant_id="tenant-a",
        trading_mode=mode,
        runner_id=UUID(int=1),
        deployment_instance_id=UUID(int=2),
        deployment_spec_id=UUID(int=3),
        deployment_spec_digest="a" * 64,
        generation=1,
        strategy_id=UUID(int=4),
        capability_version_id=UUID(int=5),
        capability_version=1,
        capability_manifest_digest="b" * 64,
    )


def account(*, usdt="1000.50000000", extra=(), positions=()):
    return {
        "assets": [
            {"asset": "USDT", "walletBalance": usdt, "marginBalance": "1", "updateTime": 7},
            {"asset": "BNB", "walletBalance": "0.00000000", "updateTime": 0},
            *({"asset": a, "walletBalance": v, "updateTime": 7} for a, v in extra),
        ],
        "positions": [
            {"symbol": s, "positionSide": side, "positionAmt": q, "updateTime": 9}
            for s, side, q in positions
        ],
    }


ORDER = {
    "orderId": 11,
    "clientOrderId": "c-1",
    "symbol": "BTCUSDT",
    "side": "BUY",
    "type": "LIMIT",
    "status": "NEW",
    "origQty": "0.010",
    "executedQty": "0.000",
    "price": "50000.00",
    "stopPrice": "0.00",
}
ALGO = {
    "algoId": 11,
    "clientAlgoId": "stop/1",
    "symbol": "BTCUSDT",
    "side": "SELL",
    "orderType": "STOP_MARKET",
    "algoStatus": "NEW",
    "quantity": "0.010",
    "price": "0.00",
    "triggerPrice": "45000.00",
}


class Venue:
    """Answers each read from a script; the last entry repeats."""

    def __init__(self, *states, skew_ms=0, used_weight=100, step_ms=20):
        self.states = list(states) or [{}]
        self.skew_ms = skew_ms
        self.used_weight = used_weight
        self.step_ms = step_ms
        self.now_ns = T0_MS * 10**6
        self.passes = 0
        self.slept = []

    def _tick(self):
        self.now_ns += self.step_ms * 10**6

    def _state(self):
        return self.states[min(self.passes, len(self.states) - 1)]

    def opening_account(self):
        self._tick()
        return copy.deepcopy(self._state().get("account", account()))

    def opening_account_config(self):
        self._tick()
        return {
            "multiAssetsMargin": False,
            "dualSidePosition": False,
            **self._state().get("config", {}),
        }

    def opening_orders(self):
        self._tick()
        return copy.deepcopy(self._state().get("orders", []))

    def opening_algo_orders(self):
        self._tick()
        rows = copy.deepcopy(self._state().get("algo", []))
        self.passes += 1
        return rows

    def server_time_ms(self):
        return self.now_ns // 10**6 + self.skew_ms

    def clock(self):
        return self.now_ns

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now_ns += int(seconds * 10**9)


def collector(venue, mode="testnet"):
    return BinanceOpeningInventoryCollector(
        BinanceInventoryScope(authority(mode), "binance_perpetual", UID, "c" * 64),
        venue,
        clock_ns=venue.clock,
        monotonic_ns=venue.clock,
        sleep=venue.sleep,
    )


async def collect(venue, mode="testnet"):
    result = await collector(venue, mode).collect()
    OpeningInventory.model_validate(result.inventory)
    return result


@pytest.mark.parametrize(("mode", "network"), [("testnet", "testnet"), ("live", "mainnet")])
async def test_flat_account_is_an_openable_capture(mode, network):
    venue = Venue()
    result = await collect(venue, mode)
    inventory = result.inventory
    assert inventory["scope"]["source"] == {
        "kind": "binance_usdm_account",
        "network": network,
        "account_uid": UID,
    }
    assert all(inventory["completeness"].values())
    assert inventory["inventory_complete"] is True
    binding = inventory["equity_binding"]
    assert (binding["status"], binding["amount"], binding["currency"]) == (
        "coherent",
        "1000.5",
        "USDT",
    )
    capture = inventory["native_capture"]
    assert capture["server_time_ms"] == T0_MS + 80
    assert capture["read_window_ms"] == 160
    assert "node_instance_id" not in capture
    assert binding["observed_at"] == inventory["observations"]["balances"]["source_time"]
    assert [row["raw_asset_code"] for row in inventory["observations"]["balances"]["rows"]] == [
        "USDT"
    ]
    assert result.boundary_unverified is False


async def test_an_emptied_account_opens_at_zero():
    inventory = (await collect(Venue({"account": account(usdt="0.00000000")}))).inventory
    assert inventory["equity_binding"]["amount"] == "0"
    assert inventory["observations"]["balances"]["rows"] == []


async def test_positions_and_both_order_kinds_are_complete_but_not_openable():
    state = {
        "account": account(positions=[("BTCUSDT", "BOTH", "-0.010"), ("ETHUSDT", "BOTH", "0.0")]),
        "orders": [ORDER],
        "algo": [ALGO],
    }
    inventory = (await collect(Venue(state))).inventory
    assert all(inventory["completeness"].values())
    assert inventory["inventory_complete"] is False
    assert inventory["equity_binding"]["reason"] == "independent_risk_observation"
    (position,) = inventory["observations"]["positions"]["rows"]
    assert (position["position_id"], position["quantity"]) == ("BTCUSDT:BOTH", "-0.01")
    algo, order = inventory["observations"]["ordinary_orders"]["rows"]
    assert (order["order_id"], order["venue_order_id"], order["client_order_id"]) == (
        "order:11",
        "11",
        "c-1",
    )
    assert order["trigger_price"] is None
    # A client id the contract cannot spell is left out; the order itself is not.
    assert (algo["order_id"], algo["client_order_id"], algo["trigger_price"]) == (
        "algo:11",
        None,
        "45000",
    )


async def test_a_stop_that_closes_the_position_may_name_no_quantity():
    algo = {**ALGO, "closePosition": True, "quantity": ""}
    inventory = (await collect(Venue({"algo": [algo]}))).inventory
    assert inventory["observations"]["ordinary_orders"]["rows"][0]["original_quantity"] == "0"


async def test_another_asset_stays_visible_and_blocks_opening():
    state = {"account": account(extra=[("BFUSD", "3.00000000")])}
    inventory = (await collect(Venue(state))).inventory
    assert all(inventory["completeness"].values())
    assert inventory["inventory_complete"] is False
    assert inventory["reasons"] == ["denomination_unmapped"]
    rows = inventory["observations"]["balances"]["rows"]
    assert [(row["raw_asset_code"], row["denomination"]) for row in rows] == [
        ("BFUSD", None),
        ("USDT", "USDT"),
    ]


async def test_a_negative_wallet_balance_is_a_liability():
    inventory = (await collect(Venue({"account": account(usdt="-2.50000000")}))).inventory
    assert inventory["completeness"]["liabilities"] is False
    assert inventory["observations"]["liabilities"]["rows"][0]["amount"] == "2.5"
    assert inventory["inventory_complete"] is False


@pytest.mark.parametrize(
    ("config", "dimension"),
    [({"multiAssetsMargin": True}, "liabilities"), ({"dualSidePosition": True}, "positions")],
)
async def test_an_unsupported_account_mode_has_no_capture(config, dimension):
    inventory = (await collect(Venue({"config": config}))).inventory
    assert inventory["native_capture"] is None
    assert inventory["completeness"][dimension] is False
    assert not any(value is True for value in inventory["completeness"].values())


async def test_price_moves_do_not_break_the_boundary():
    second = account()
    second["assets"][0]["marginBalance"] = "2"
    venue = Venue({}, {"account": second})
    assert (await collect(venue)).inventory["inventory_complete"] is True
    assert venue.passes == 2


async def test_a_state_that_settles_on_the_second_try_is_captured():
    venue = Venue({"account": account(usdt="1")}, {})
    result = await collect(venue)
    assert result.inventory["inventory_complete"] is True
    assert venue.passes == 4


async def test_a_state_that_keeps_moving_proves_nothing_and_asks_for_another_reading():
    venue = Venue(*({"account": account(usdt=str(n))} for n in range(1, 9)))
    result = await collect(venue)
    assert venue.passes == 6
    assert result.boundary_unverified is True
    inventory = result.inventory
    assert inventory["native_capture"] is None
    assert inventory["completeness"]["common_boundary"] is False
    assert "common_boundary_unverified" in inventory["reasons"]


async def test_heavy_use_of_the_request_budget_stops_the_repeats():
    venue = Venue(
        *({"account": account(usdt=str(n))} for n in range(1, 9)),
        used_weight=1201,
    )
    assert (await collect(venue)).boundary_unverified is True
    assert venue.passes == 2


async def test_a_reading_slower_than_its_window_is_no_capture():
    venue = Venue(step_ms=1300)
    # Each server time is still the host's own, so only the window refuses it.
    assert (await collect(venue)).inventory["native_capture"] is None


@pytest.mark.parametrize("skew_ms", [1001, -1001])
async def test_clocks_too_far_apart_refuse_the_observation(skew_ms):
    with pytest.raises(BinanceClockSkewError):
        await collect(Venue(skew_ms=skew_ms))


async def test_a_venue_clock_ahead_of_the_host_is_waited_for():
    venue = Venue(skew_ms=900)
    inventory = (await collect(venue)).inventory
    assert venue.slept
    assert venue.now_ns >= inventory["native_capture"]["server_time_ms"] * 10**6


async def test_more_rows_than_an_inventory_carries_are_never_shortened():
    orders = [{**ORDER, "orderId": number} for number in range(1, 194)]
    inventory = (await collect(Venue({"orders": orders}))).inventory
    read = inventory["observations"]["ordinary_orders"]
    assert (read["status"], read["rows"], read["reason"]) == (
        "unavailable",
        None,
        "wire_dimension_unavailable",
    )
    assert inventory["completeness"]["balances"] is True
    assert inventory["completeness"]["ordinary_orders"] is False
    assert inventory["completeness"]["common_boundary"] is False


async def test_a_symbol_the_contract_cannot_spell_leaves_the_dimension_unknown():
    state = {"account": account(positions=[("币安人生USDT", "BOTH", "1")])}
    inventory = (await collect(Venue(state))).inventory
    assert inventory["observations"]["positions"]["status"] == "unavailable"
    assert inventory["completeness"]["positions"] is False


async def test_a_number_that_is_not_exact_is_refused():
    broken = account()
    broken["assets"][0]["walletBalance"] = 1.5
    with pytest.raises(Exception, match="walletBalance"):
        await collect(Venue({"account": broken}))


async def test_release_needs_two_openable_captures_in_a_row_five_seconds_apart():
    venue = Venue()
    source = collector(venue)
    await source.collect()
    assert source.release_ready is False
    await source.collect()
    assert source.release_ready is False
    venue.now_ns += 5_000 * 10**6
    await source.collect()
    assert source.release_ready is True
    venue.states = [{"orders": [ORDER]}]
    await source.collect()
    assert source.release_ready is False
    venue.states = [{}]
    venue.now_ns += 5_000 * 10**6
    await source.collect()
    assert source.release_ready is False


async def test_a_pause_invalidates_even_a_pair_of_otherwise_coherent_captures():
    venue = Venue()
    provider = collector(venue)
    await provider.collect()
    venue.sleep(7)
    await provider.collect()
    assert provider.release_ready
    venue.sleep(16)
    assert not provider.release_ready
