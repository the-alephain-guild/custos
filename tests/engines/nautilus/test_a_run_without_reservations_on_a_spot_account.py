"""The offline lane books no reservations. A close there still buys nothing back.

The engine and its short are those of ``test_a_false_spot_short_is_not_bought_back``.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

pytest.importorskip("nautilus_trader")

from custos.core.execution_history import ExecutionHistoryRun  # noqa: E402
from custos.engines.nautilus.host import NtTradingNodeHost  # noqa: E402
from custos.offline.execution_history import OfflineExecutionHistory  # noqa: E402
from tests.engines.nautilus.test_a_false_spot_short_is_not_bought_back import (  # noqa: E402
    _SPOT,
    _Cache,
    short,  # noqa: F401 - fixture
)

_INSTANCE = "20000000-0000-4000-8000-000000000001"


class _Sends:
    """A strategy whose calls to the engine are only written down."""

    def __init__(self) -> None:
        self.sent: list[tuple] = []

    def submit_order(self, order, *, position_id=None) -> None:
        self.sent.append(("order", order, position_id))

    def submit_order_list(self, order_list) -> None:
        self.sent.append(("list", order_list))

    def close_position(self, position, *_args) -> None:
        self.sent.append(("close", position))

    def close_all_positions(self, instrument_id, *_args) -> None:
        self.sent.append(("close_all", instrument_id))

    def market_exit(self) -> None:
        self.sent.append(("exit",))


def _gated(cache, connector: str = "binance"):
    host, strategy = NtTradingNodeHost(), _Sends()
    host._install_spot_close_gate(_INSTANCE, strategy, cache, connector)  # noqa: SLF001
    return host, strategy


_CLOSES = {
    "reduce_only": lambda s, d, p: s.submit_order(d["reduce_only_buy"]),
    "by_name": lambda s, d, p: s.submit_order(order=d["reduce_only_buy"]),
    "in_a_list": lambda s, d, p: s.submit_order_list(
        SimpleNamespace(orders=[d["sell"], d["reduce_only_buy"]])
    ),
    "close_position": lambda s, d, p: s.close_position(p),
    "close_position_by_name": lambda s, d, p: s.close_position(position=p),
    "close_all": lambda s, d, p: s.close_all_positions(_SPOT.id),
    "close_all_by_name": lambda s, d, p: s.close_all_positions(instrument_id=_SPOT.id),
    "market_exit": lambda s, d, p: s.market_exit(),
}


@pytest.mark.parametrize("close", _CLOSES.values(), ids=_CLOSES)
def test_no_close_buys(short, close) -> None:  # noqa: F811
    engine, drafts, position = short
    _host, strategy = _gated(engine.cache)
    close(strategy, drafts, position)
    assert strategy.sent == []


@pytest.mark.parametrize("draft", ["buy", "buy_stop", "sell", "sell_stop", "reduce_only_sell"])
def test_what_the_strategy_decides_goes_out_as_it_came(short, draft) -> None:  # noqa: F811
    engine, drafts, _position = short
    _host, strategy = _gated(engine.cache)
    strategy.submit_order(drafts[draft], position_id="P-1")
    assert strategy.sent == [("order", drafts[draft], "P-1")]


@pytest.mark.parametrize("close", _CLOSES.values(), ids=_CLOSES)
def test_a_perpetual_closes_as_before(short, close) -> None:  # noqa: F811
    engine, drafts, position = short
    host, strategy = _gated(engine.cache, "binance_perpetual")
    close(strategy, drafts, position)
    assert len(strategy.sent) == 1 and host._spot_views == {}  # noqa: SLF001


def test_a_short_that_cannot_be_judged_is_not_closed(short) -> None:  # noqa: F811
    engine, _drafts, position = short
    _host, strategy = _gated(_Cache(engine.cache, None))
    strategy.close_position(position)

    class Unreadable:
        def __getattr__(self, name):
            raise RuntimeError("the cache cannot be read")

    _host, blind = _gated(Unreadable())
    blind.close_position(position)
    assert strategy.sent == blind.sent == []


def test_the_host_asks_it_what_it_asks_a_gate(short) -> None:  # noqa: F811
    engine, _drafts, position = short
    host = NtTradingNodeHost()
    asked = []

    def bought(instance: str) -> dict[str, Decimal]:
        asked.append(instance)
        return {str(_SPOT.id): Decimal(1)}

    host.bind_bought_quantities(bought)
    host._install_spot_close_gate(_INSTANCE, _Sends(), engine.cache, "binance")  # noqa: SLF001
    runtime = SimpleNamespace(cache=engine.cache, strategies=())
    assert host._is_spot(_INSTANCE)  # noqa: SLF001
    assert host._false_spot_shorts(_INSTANCE, runtime, [position]) == {str(_SPOT.id)}  # noqa: SLF001
    # 0.3 were there and 0.1 were sold; the short the engine shows hides none of them.
    assert host._loose_coins(_INSTANCE, runtime) == {str(_SPOT.id): "0.20000000"}  # noqa: SLF001
    assert asked == [_INSTANCE]


def test_where_nothing_is_kept_no_coin_is_taken_for_the_deployments(short) -> None:  # noqa: F811
    engine, _drafts, _position = short
    host, _strategy = _gated(engine.cache)
    runtime = SimpleNamespace(cache=engine.cache, strategies=())
    assert host._loose_coins(_INSTANCE, runtime) == {}  # noqa: SLF001


# ---- what the offline lane keeps of its purchases ------------------------------------------


class _Lane:
    def __init__(self, path: Path) -> None:
        path.touch()
        self.history = OfflineExecutionHistory(path)
        self.number = 0

    def run(self, number: int, connector: str = "binance") -> None:
        run = ExecutionHistoryRun(
            run_id=UUID(int=number),
            mode="testnet",
            origin="offline_unsigned",
            account_scope=None,
            connector=connector,
            strategy_digest="a" * 64,
            configuration_digest="b" * 64,
        )
        self.history._runs[_INSTANCE] = (run, "c" * 64, number)  # noqa: SLF001

    def fill(self, side: str, quantity: str, trade: str | None = None, pair="BTCUSDT.BINANCE"):
        self.number += 1
        name = trade or f"t-{self.number}"
        self.history.record(
            _INSTANCE,
            "fill",
            {
                "ts_event": "2026-12-24T00:00:00Z",
                "commission": "0.1 USDT",
                "trade_id": name,
                "venue_order_id": f"v-{name}",
                "instrument_id": pair,
                "order_side": f"OrderSide.{side}",
                "last_qty": quantity,
                "last_px": "80000",
            },
        )

    def bought(self) -> dict[str, Decimal]:
        return self.history.bought(_INSTANCE)


@pytest.fixture
def lane(tmp_path) -> _Lane:
    lane = _Lane(tmp_path / "offline.sqlite3")
    lane.run(1)
    return lane


def test_purchases_are_known_after_a_restart(lane) -> None:
    lane.fill("BUY", "0.3")
    lane.fill("SELL", "0.1")
    lane.fill("BUY", "2", pair="ETHUSDT.BINANCE")
    lane.fill("SELL", "2", pair="ETHUSDT.BINANCE")
    lane.run(2)
    lane.fill("BUY", "0.05")
    assert lane.bought() == {"BTCUSDT.BINANCE": Decimal("0.25")}


def test_a_sale_of_other_coins_hides_no_later_purchase(lane) -> None:
    lane.fill("SELL", "0.4")
    lane.fill("BUY", "0.3")
    assert lane.bought() == {"BTCUSDT.BINANCE": Decimal("0.3")}


def test_a_fill_told_again_to_a_later_run_counts_once(lane) -> None:
    lane.fill("BUY", "0.3", "same")
    lane.run(2)
    lane.fill("BUY", "0.3", "same")
    assert lane.bought() == {"BTCUSDT.BINANCE": Decimal("0.3")}


def test_another_connector_is_another_account(lane) -> None:
    lane.fill("BUY", "0.3")
    lane.run(2, "okx")
    assert lane.bought() == {}
