"""One trading mode reaches one Binance environment, on every route.

Orders, prices, account events and the independent ledger each have their own host.
If one of them belongs to another environment, orders are placed on one exchange and
judged against another: this is what the testnet mode did when it traded on the old
testnet while its futures ledger read Demo.

The hosts live inside the adapter, which does not hand them out, so the table below
restates its mapping functions at the pinned tag. A pin test fails when the installed
adapter changes, so the table is read again instead of trusted.
"""

from __future__ import annotations

from importlib.metadata import version
from urllib.parse import urlsplit

import pytest

pytest.importorskip("nautilus_trader")

from nautilus_trader.adapters.binance import (  # noqa: E402
    BinanceEnvironment,
    BinanceProductType,
    BinanceSpotMarketDataMode,
)

from custos.engines.nautilus import venue_binance  # noqa: E402

# The adapter the table was read from: crates/adapters/binance at tag
# ``guild-v2.0.0rc5+sodex.3`` (src/common/urls.rs, src/common/consts.rs, and where the
# clients pick a default: src/futures/execution.rs, src/spot/execution.rs,
# src/spot/data.rs, src/spot/websocket/streams/client.rs).
_TABLE_READ_FROM = "2.0.0rc5+sodex.3"

_REST = {
    ("spot", "DEMO"): "demo-api.binance.com",
    ("spot", "LIVE"): "api.binance.com",
    ("futures", "DEMO"): "demo-fapi.binance.com",
    ("futures", "LIVE"): "fapi.binance.com",
}
_STREAM = {
    ("spot", "DEMO"): "demo-stream.binance.com",
    ("spot", "LIVE"): "stream.binance.com",
    ("futures", "DEMO"): "demo-fstream.binance.com",
    ("futures", "LIVE"): "fstream.binance.com",
}
# Spot account events arrive over the WebSocket API whether or not orders go that way.
_SPOT_EVENTS = {"DEMO": "demo-ws-api.binance.com", "LIVE": "ws-api.binance.com"}
# The futures WebSocket order channel: Demo has none and falls back to the old testnet.
_FUTURES_WS_ORDERS = {"DEMO": "testnet.binancefuture.com", "LIVE": "ws-fapi.binance.com"}
# The spot SBE market-data stream has one host for every environment.
_SPOT_SBE = "stream-sbe.binance.com"

_DEMO_HOSTS = frozenset(
    {
        "demo-api.binance.com",
        "demo-stream.binance.com",
        "demo-ws-api.binance.com",
        "demo-fapi.binance.com",
        "demo-fstream.binance.com",
    }
)
_LIVE_HOSTS = frozenset(
    {
        "api.binance.com",
        "stream.binance.com",
        "stream-sbe.binance.com",
        "ws-api.binance.com",
        "fapi.binance.com",
        "fstream.binance.com",
        "ws-fapi.binance.com",
    }
)


def _spec(connector: str, mode: str) -> dict:
    return {
        "connector": connector,
        "trading_mode": mode,
        "pairs": ["BTC-USDT"],
        "leverage": 1 if connector == "binance" else 3,
        "promotion_id": "44444444-4444-4444-8444-444444444444",
        "promotion_evidence_digest": "a" * 64,
    }


_CREDENTIAL = {
    "api_key": "test-key",
    "api_secret": "test-secret",
    "permission_scope": "trade_no_withdraw",
}


def _forwarded(monkeypatch, config_name: str) -> dict:
    captured: dict = {}
    original = getattr(venue_binance, config_name)

    def _record(**kwargs):
        captured.update(kwargs)
        return original(**kwargs)

    monkeypatch.setattr(venue_binance, config_name, _record)
    return captured


def _environment(value: object) -> str:
    # The adapter's enum cannot be a dictionary key.
    named = [n for n in ("DEMO", "LIVE") if value == getattr(BinanceEnvironment, n)]
    assert len(named) == 1, f"neither Demo nor production: {value}"
    return named[0]


def _hosts(monkeypatch, connector: str, mode: str) -> dict[str, str]:
    """Every host a deployment in ``mode`` would reach, by what it is reached for."""
    spec = _spec(connector, mode)
    data = _forwarded(monkeypatch, "BinanceDataClientConfig")
    execution = _forwarded(monkeypatch, "BinanceExecutionClientConfig")
    venue_binance.build_data_client_config_for_mode(spec, _CREDENTIAL, mode)
    builder = getattr(venue_binance, f"build_exec_client_config_{mode}")
    builder(spec, _CREDENTIAL)

    product = "spot" if connector == "binance" else "futures"
    expected_product = BinanceProductType.SPOT if product == "spot" else BinanceProductType.USD_M
    for config in (data, execution):
        assert config["product_type"] == expected_product
        # An override would take the place of the table below.
        assert not {"base_url_http", "base_url_ws", "base_url_ws_trading"} & set(config)
    data_env = _environment(data["environment"])
    exec_env = _environment(execution["environment"])

    # Left out, the adapter turns the WebSocket order channel on.
    ws_orders = execution.get("use_ws_trading", True)
    hosts = {
        "prices over REST": _REST[product, data_env],
        "orders over REST": _REST[product, exec_env],
        "ledger": urlsplit(venue_binance.venue_ledger_source(spec, _CREDENTIAL)._base_url).netloc,
    }
    if product == "spot":
        json_feed = data["spot_market_data_mode"] == BinanceSpotMarketDataMode.Json
        hosts["price stream"] = _STREAM[product, data_env] if json_feed else _SPOT_SBE
        hosts["account events"] = _SPOT_EVENTS[exec_env]
    else:
        hosts["price stream"] = _STREAM[product, data_env]
        hosts["account events"] = _STREAM[product, exec_env]
        if ws_orders:
            hosts["orders over WebSocket"] = _FUTURES_WS_ORDERS[exec_env]
    return hosts


def test_the_table_was_read_from_the_installed_adapter() -> None:
    assert version("nautilus-trader") == _TABLE_READ_FROM, (
        "the Binance adapter changed: read its host mapping again and update this file"
    )


@pytest.mark.parametrize("connector", ["binance", "binance_perpetual"])
def test_testnet_reaches_demo_and_nothing_else(monkeypatch, connector: str) -> None:
    hosts = _hosts(monkeypatch, connector, "testnet")

    assert set(hosts.values()) <= _DEMO_HOSTS, hosts


@pytest.mark.parametrize("connector", ["binance", "binance_perpetual"])
def test_live_reaches_production_and_nothing_else(monkeypatch, connector: str) -> None:
    hosts = _hosts(monkeypatch, connector, "live")

    assert set(hosts.values()) <= _LIVE_HOSTS, hosts


@pytest.mark.parametrize("mode", ["testnet", "live"])
@pytest.mark.parametrize("connector", ["binance", "binance_perpetual"])
def test_orders_go_out_over_rest_in_both_modes(monkeypatch, connector: str, mode: str) -> None:
    # The same order path on Demo and live: what is qualified is what trades.
    execution = _forwarded(monkeypatch, "BinanceExecutionClientConfig")

    getattr(venue_binance, f"build_exec_client_config_{mode}")(_spec(connector, mode), _CREDENTIAL)

    assert execution["use_ws_trading"] is False
