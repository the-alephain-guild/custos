"""A Binance strategy starts only at the leverage it was signed for.

The first half asks the check itself. The second runs the host's own node, NautilusTrader's
Binance client included, against an exchange on the loopback address, with a strategy that
sends an order the moment it starts. That is the worst case: without a safety gate, as on the
offline lane, nothing but the check stands between the start and that order.
"""

from __future__ import annotations

import asyncio
import gc
import http.client
from types import SimpleNamespace

import pytest

pytest.importorskip("nautilus_trader")

from nautilus_trader.adapters.binance import (  # noqa: E402
    BinanceDataClientConfig,
    BinanceExecutionClientConfig,
)
from nautilus_trader.model import (  # noqa: E402
    InstrumentId,
    OrderSide,
    Price,
    Quantity,
)
from nautilus_trader.trading import Strategy, StrategyConfig  # noqa: E402
from structlog.testing import capture_logs  # noqa: E402

from custos.core.engine_protocol import (  # noqa: E402
    EngineDeploymentRefused,
    EngineLifecycleAuthority,
)
from custos.engines.nautilus import binance_leverage_check as subject  # noqa: E402
from custos.engines.nautilus import binance_rest, venue_binance  # noqa: E402
from custos.engines.nautilus import host as nautilus_host  # noqa: E402
from custos.engines.nautilus.binance_account_reader import Reading  # noqa: E402
from custos.engines.nautilus.binance_leverage_check import (  # noqa: E402
    LeverageCheck,
    LeverageUnread,
    needs_leverage_check,
)
from custos.engines.nautilus.binance_rest import BinanceTimeout  # noqa: E402
from custos.engines.nautilus.host import NtTradingNodeHost  # noqa: E402
from tests.fixtures.binance_futures_loopback import BinanceFuturesLoopback  # noqa: E402
from tests.fixtures.trading_scope import declare_trading_scope_of  # noqa: E402
from tests.test_nt_trading_node_host import _Artifact, _credential, _spec  # noqa: E402


class _Started:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def on_start(self) -> None:
        self.calls.append("start")

    def on_stop(self) -> None:
        self.calls.append("stop")


class _Account:
    """Answers each read with the next of ``answers``; the last one stays."""

    def __init__(self, *answers: object) -> None:
        self.answers = list(answers)
        self.asked: list[str] = []

    def __call__(self, symbol: str) -> Reading[int]:
        self.asked.append(symbol)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return Reading(answer, None, 1_766_577_600_123, None)


def _installed(account: _Account, signed: dict[str, int] | None = None, **clock: object):
    strategy, findings, waits = _Started(), [], []
    check = LeverageCheck(
        signed or {"BTCUSDT": 5}, account, findings.append, sleep=waits.append, **clock
    )
    check.install(strategy)
    return strategy, check, findings, waits


def test_the_signed_leverage_lets_the_strategy_start_and_stop() -> None:
    account = _Account(5)
    strategy, check, findings, waits = _installed(account, {"BTCUSDT": 5, "ETHUSDT": 5})
    strategy.on_start()
    strategy.on_stop()
    assert strategy.calls == ["start", "stop"]
    assert account.asked == ["BTCUSDT", "ETHUSDT"]
    assert (check.failure, findings, waits) == (None, [], [])


def test_another_leverage_ends_the_start_before_the_strategy_has_a_part_in_it() -> None:
    account = _Account(5, 20)
    strategy, check, (*_none,), waits = _installed(account, {"BTCUSDT": 5, "ETHUSDT": 5})
    with pytest.raises(EngineDeploymentRefused) as refused:
        strategy.on_start()
    strategy.on_stop()  # the engine calls it after a start that failed
    assert strategy.calls == []
    assert refused.value.reason_code == "leverage_mismatch"
    assert "ETHUSDT is signed for 5x and the account stands at 20x" in str(refused.value)
    assert check.failure is refused.value
    assert account.asked == ["BTCUSDT", "ETHUSDT", "ETHUSDT"]
    assert waits == [subject.SECOND_READ_AFTER_SECS]


def test_the_finding_names_symbol_both_figures_and_the_time_of_the_read() -> None:
    strategy, _check, findings, _waits = _installed(_Account(20))
    with pytest.raises(EngineDeploymentRefused):
        strategy.on_start()
    (found,) = findings
    assert (found.symbol, found.signed_leverage, found.account_leverage, found.read_at_ms) == (
        "BTCUSDT",
        5,
        20,
        1_766_577_600_123,
    )


def test_a_first_answer_that_was_late_is_not_a_mismatch() -> None:
    strategy, check, findings, waits = _installed(_Account(20, 5))
    strategy.on_start()
    assert strategy.calls == ["start"]
    assert (check.failure, findings) == (None, [])
    assert waits == [subject.SECOND_READ_AFTER_SECS]


@pytest.mark.parametrize("answers", [(BinanceTimeout("late", may_have_arrived=True),), (20,)])
def test_a_leverage_that_cannot_be_read_is_not_called_a_mismatch(answers) -> None:
    account = _Account(*answers, BinanceTimeout("late", may_have_arrived=True))
    strategy, check, findings, _waits = _installed(account)
    with pytest.raises(LeverageUnread):
        strategy.on_start()
    strategy.on_stop()
    assert strategy.calls == []
    assert isinstance(check.failure, LeverageUnread)
    assert [(f.reason_code, f.account_leverage) for f in findings] == [("leverage_unread", None)]


def test_no_further_symbol_is_asked_for_once_the_time_is_up() -> None:
    now = iter([0.0, 1.0, subject.CHECK_BUDGET_SECS])
    account = _Account(5)
    strategy, _check, findings, _waits = _installed(
        account, {"BTCUSDT": 5, "ETHUSDT": 5}, monotonic=lambda: next(now)
    )
    with pytest.raises(LeverageUnread):
        strategy.on_start()
    assert account.asked == ["BTCUSDT"]
    assert [f.symbol for f in findings] == ["ETHUSDT"]


def test_an_error_nobody_expected_still_keeps_the_strategy_from_starting() -> None:
    strategy, check, _findings, _waits = _installed(_Account(ZeroDivisionError()))
    with pytest.raises(ZeroDivisionError):
        strategy.on_start()
    strategy.on_stop()
    assert strategy.calls == []
    assert isinstance(check.failure, LeverageUnread)


def test_a_check_without_symbols_is_refused() -> None:
    with pytest.raises(ValueError):
        LeverageCheck({}, _Account(5), lambda _finding: None)


@pytest.mark.parametrize(
    ("connector", "mode", "needed"),
    [
        ("binance_perpetual", "testnet", True),
        ("binance_perpetual", "live", True),
        ("binance_perpetual", "sandbox", False),
        ("binance", "live", False),
        ("okx_perpetual", "live", False),
    ],
)
def test_it_covers_binance_perpetuals_with_an_account(connector, mode, needed) -> None:
    assert needs_leverage_check(connector, mode) is needed


@pytest.mark.parametrize(
    ("mode", "host"), [("testnet", "demo-fapi.binance.com"), ("live", "fapi.binance.com")]
)
def test_the_read_goes_to_the_deployments_exchange_through_the_operators_proxy(
    monkeypatch, mode, host
) -> None:
    proxy, reached = object(), []

    def connect_to(through):
        def connection(name: str, _timeout: float):
            reached.append((through, name))
            raise OSError("nothing is reached here")

        return connection

    monkeypatch.setattr(binance_rest, "_connect_to", connect_to)
    read = subject.leverage_reader({"trading_mode": mode}, _credential(), proxy)
    with pytest.raises((binance_rest.BinanceRestError, OSError)):
        read("BTCUSDT")
    assert reached == [(proxy, host)]


# ---- on a real node ---------------------------------------------------------------------


class _Eager(Strategy):
    """Sends an order as it starts, and says what the engine called."""

    config = None  # what it trades, for the host's scope check

    def __new__(cls, config: StrategyConfig):
        return super().__new__(cls, config)

    def __init__(self, config: StrategyConfig) -> None:
        super().__init__(config)
        self.calls: list[str] = []

    def on_start(self) -> None:
        self.calls.append("start")
        self.submit_order(
            self.order_factory.limit(
                InstrumentId.from_str("BTCUSDT-PERP.BINANCE"),
                OrderSide.BUY,
                Quantity.from_str("0.010"),
                Price.from_str("10000.0"),
            )
        )

    def on_stop(self) -> None:
        self.calls.append("stop")


@pytest.fixture
def at(monkeypatch: pytest.MonkeyPatch):
    """Points the host's Binance clients, and the check's own, at a loopback exchange."""

    def point(exchange: BinanceFuturesLoopback) -> None:
        http_url = f"http://127.0.0.1:{exchange.port}"
        ws_url = f"ws://127.0.0.1:{exchange.port}/ws"
        keys = {"api_key": "test-key", "api_secret": "test-secret"}
        build_data = venue_binance.build_data_client_config_for_mode
        build_exec = venue_binance.build_exec_client_config_testnet

        def data(spec, credential, mode, *, proxy=None):
            made = build_data(spec, credential, mode, proxy=proxy)
            return BinanceDataClientConfig(
                product_type=made.product_type,
                environment=made.environment,
                base_url_http=http_url,
                base_url_ws=ws_url,
                instrument_provider=made.instrument_provider,
                **keys,
            )

        def execution(spec, credential, *, proxy=None):
            made = build_exec(spec, credential, proxy=proxy)
            return BinanceExecutionClientConfig(
                account_id=made.account_id,
                product_type=made.product_type,
                environment=made.environment,
                base_url_http=http_url,
                base_url_ws=ws_url,
                oms_type=made.oms_type,
                futures_leverages=made.futures_leverages,
                use_ws_trading=made.use_ws_trading,
                instrument_provider=made.instrument_provider,
                **keys,
            )

        monkeypatch.setattr(venue_binance, "build_data_client_config_for_mode", data)
        monkeypatch.setattr(venue_binance, "build_exec_client_config_testnet", execution)
        monkeypatch.setattr(
            binance_rest,
            "_connect_to",
            lambda _proxy: (
                lambda _host, timeout: http.client.HTTPConnection(
                    "127.0.0.1", exchange.port, timeout=timeout
                )
            ),
        )

    yield point
    gc.collect()  # a real node or strategy may only be dropped on this thread


async def _until(condition, secs: float = 10.0) -> None:
    for _ in range(int(secs / 0.02)):
        if condition():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("it did not happen in time")


async def _deploy(exchange: BinanceFuturesLoopback):
    spec = _spec("leverage", trading_mode="testnet", leverage=5)
    spec["nautilus_config"] = {"timeout_disconnection": 3}
    strategy = _Eager(StrategyConfig())
    declare_trading_scope_of(strategy, spec)
    host = NtTradingNodeHost()
    instance = await host.deploy(spec, _credential(), _Artifact(strategy=strategy))
    return host, instance, strategy, EngineLifecycleAuthority.from_spec(spec)


async def test_the_order_goes_out_once_the_account_stands_at_the_signed_leverage(at) -> None:
    with BinanceFuturesLoopback(leverage=20) as exchange:
        at(exchange)
        host, instance, strategy, _authority = await _deploy(exchange)
        await _until(lambda: exchange.asked("POST", "/fapi/v1/order"))
        asked = [path.rpartition("/")[2] for _method, path in exchange.requests]
        assert strategy.calls == ["start"]
        # Set by the engine, then read back, then the first order.
        assert asked.index("leverage") < asked.index("symbolConfig") < asked.index("order")
        await host.stop(instance)
        assert strategy.calls == ["start", "stop"]


async def test_no_order_goes_out_when_binance_kept_another_leverage(at) -> None:
    with (
        BinanceFuturesLoopback(leverage=20, refuse_leverage=True) as exchange,
        capture_logs() as log,
    ):
        at(exchange)
        host, instance, strategy, authority = await _deploy(exchange)
        with pytest.raises(EngineDeploymentRefused) as refused:
            await host.wait_ready(authority, timeout_secs=20)
        assert refused.value.reason_code == "leverage_mismatch"
        assert isinstance(host._leverage_findings[instance], subject.LeverageFinding)
        assert strategy.calls == []
        assert exchange.asked("POST", "/fapi/v1/leverage") >= 1
        assert not exchange.asked("POST", "/fapi/v1/order")
        assert not host.attached(instance)
        (said,) = [entry for entry in log if entry["event"] == "nt_leverage_mismatch"]
        assert said["log_level"] == "error"
        assert (said["instrument"], said["signed_leverage"], said["account_leverage"]) == (
            "BTCUSDT",
            "5",
            "20",
        )
        assert said["read_at"].endswith("Z")
        await host.stop(instance)
        assert strategy.calls == []


async def test_a_leverage_that_cannot_be_read_back_keeps_the_order_in_and_may_be_tried_again(
    at,
) -> None:
    with BinanceFuturesLoopback(leverage=20) as exchange:
        exchange.settings = lambda: (503, {"code": -1008, "msg": "Request throttled"})
        at(exchange)
        host, instance, strategy, authority = await _deploy(exchange)
        with pytest.raises(LeverageUnread):
            await host.wait_ready(authority, timeout_secs=20)
        assert strategy.calls == []
        assert not exchange.asked("POST", "/fapi/v1/order")
        # The next attempt is judged by its own reading.
        exchange.settings = None
        host, instance, strategy, authority = await _deploy(exchange)
        await _until(lambda: exchange.asked("POST", "/fapi/v1/order"))
        assert strategy.calls == ["start"]
        await host.stop(instance)


def test_a_fact_says_what_was_signed_and_what_was_read(monkeypatch) -> None:
    host, sent = NtTradingNodeHost(), []
    host._runner_fact_contexts["instance"] = (
        SimpleNamespace(authority=SimpleNamespace(stream_key="stream")),
        None,
    )
    host._runtime_logs = SimpleNamespace(
        emit_sync=lambda authority, **fact: sent.append((authority, fact))
    )
    monkeypatch.setattr(nautilus_host, "runner_fact_event_id", lambda *parts: parts)
    for reason, stands, level in (
        ("leverage_mismatch", 20, "ERROR"),
        ("leverage_unread", None, "WARN"),
    ):
        host._report_leverage(
            "instance",
            subject.LeverageFinding(reason, "BTCUSDT", 5, stands, 1_766_577_600_123, "detail"),
        )
        _authority, fact = sent.pop()
        assert (fact["component"], fact["message"], fact["level"]) == (
            "custos.leverage",
            reason,
            level,
        )
        assert fact["structured_fields"] == {
            "instrument": "BTCUSDT",
            "signed_leverage": "5",
            "account_leverage": None if stands is None else "20",
            "read_at": "2025-12-24T12:00:00.123Z",
        }


def test_a_fact_that_cannot_be_signed_changes_nothing() -> None:
    def fail(*_args, **_fields) -> None:
        raise RuntimeError("the outbox is full")

    host = NtTradingNodeHost()
    host._runner_fact_contexts["instance"] = (
        SimpleNamespace(authority=SimpleNamespace(stream_key="stream")),
        None,
    )
    host._runtime_logs = SimpleNamespace(emit_sync=fail)
    with capture_logs() as log:
        host._report_leverage(
            "instance",
            subject.LeverageFinding("leverage_mismatch", "BTCUSDT", 5, 20, 1, "detail"),
        )
    assert [e["event"] for e in log] == ["nt_leverage_mismatch", "nt_leverage_fact_failed"]
