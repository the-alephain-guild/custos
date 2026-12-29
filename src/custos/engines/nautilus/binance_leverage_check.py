"""Refuse to start a Binance strategy on an account whose leverage is not the signed one.

The engine asks Binance to set the leverage while it connects. When Binance refuses, the
engine logs a warning and goes on, so the account keeps the leverage it had. Nothing else
would notice: the signed figure is what every calculation uses.

The check runs in the strategy's ``on_start``, before the strategy's own. The engine calls it
after its clients are connected and the leverage was set, and a strategy that has not started
has subscribed to nothing and sent no order. What it raises there ends the run before any
order, with or without a safety gate, so both lanes are covered by one check. The engine then
calls ``on_stop``; that is kept from the strategy as well, because it may withdraw the stops
that an earlier run left at the venue.

The reads block the event loop. At this moment it serves a node that does nothing else yet,
and ``READ_LIMITS`` and ``CHECK_BUDGET_SECS`` bound the wait.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from custos.core.engine_protocol import EngineDeploymentRefused
from custos.core.venue_proxy import VenueProxy
from custos.engines.nautilus.binance_account_reader import BinanceAccountReader, Reading
from custos.engines.nautilus.binance_rest import BinanceRestClient, BinanceRestError, RestLimits
from custos.engines.nautilus.strategy_hooks import install_hook

LEVERAGE_MISMATCH = "leverage_mismatch"
LEVERAGE_UNREAD = "leverage_unread"

READ_LIMITS = RestLimits(connect_secs=3.0, read_secs=5.0, total_secs=8.0, receive_window_ms=5_000)
# No further symbol is asked for once this much time went by.
CHECK_BUDGET_SECS = 20.0
# A refusal is final, so it takes two answers with this much time between them.
SECOND_READ_AFTER_SECS = 1.0


@dataclass(frozen=True, slots=True)
class LeverageFinding:
    """What stopped a start: another leverage at Binance, or none that could be read."""

    reason_code: str
    symbol: str
    signed_leverage: int
    account_leverage: int | None
    read_at_ms: int
    detail: str

    def refusal(self) -> EngineDeploymentRefused | LeverageUnread:
        if self.reason_code == LEVERAGE_MISMATCH:
            return EngineDeploymentRefused(self.reason_code, self.detail)
        return LeverageUnread(self.detail)

    def __str__(self) -> str:
        return self.detail


class LeverageUnread(RuntimeError):
    """The account's leverage could not be read. The start may be tried again."""


def needs_leverage_check(connector: str, trading_mode: str) -> bool:
    """Spot has no leverage, and the sandbox has no account at Binance."""
    return connector == "binance_perpetual" and trading_mode in {"testnet", "live"}


def leverage_reader(
    spec: Mapping[str, Any], credential: Mapping[str, Any], proxy: VenueProxy | None
) -> Callable[[str], Reading[int]]:
    client = BinanceRestClient(
        trading_mode=str(spec["trading_mode"]).lower(),
        credential=credential,
        limits=READ_LIMITS,
        proxy=proxy,
    )
    reader = BinanceAccountReader(client.reads())

    def read(symbol: str) -> Reading[int]:
        found = reader.position(symbol)
        return Reading(
            found.value.settings.leverage, found.venue_time_ms, found.read_at_ms, found.used_weight
        )

    return read


class LeverageCheck:
    """One start's check. ``failure`` says afterwards why the start was ended, if it was."""

    def __init__(
        self,
        signed: Mapping[str, int],
        read: Callable[[str], Reading[int]],
        report: Callable[[LeverageFinding], None],
        *,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        now_ms: Callable[[], int] = lambda: time.time_ns() // 1_000_000,
    ) -> None:
        if not signed:
            raise ValueError("a leverage check needs the symbols of the deployment")
        self._signed = dict(signed)
        self._read = read
        self._report = report
        self._sleep = sleep
        self._monotonic = monotonic
        self._now_ms = now_ms
        self.failure: EngineDeploymentRefused | LeverageUnread | None = None

    def install(self, strategy: Any) -> None:
        def before_start(on_start: Callable[[], None]) -> Callable[[], None]:
            def checked() -> None:
                self._run()
                on_start()

            return checked

        def unless_refused(on_stop: Callable[[], None]) -> Callable[[], None]:
            def stopping() -> None:
                if self.failure is None:
                    on_stop()

            return stopping

        install_hook(strategy, "on_start", before_start)
        install_hook(strategy, "on_stop", unless_refused)

    def _run(self) -> None:
        # Set first: whatever ends the check early, the strategy counts as not started.
        self.failure = LeverageUnread("the leverage check did not finish")
        finding = self._find()
        if finding is None:
            self.failure = None
            return
        self.failure = finding.refusal()
        self._report(finding)
        raise self.failure

    def _find(self) -> LeverageFinding | None:
        ends = self._monotonic() + CHECK_BUDGET_SECS
        for symbol, signed in self._signed.items():
            try:
                reading = self._ask(symbol, ends)
                if reading.value != signed:
                    self._sleep(SECOND_READ_AFTER_SECS)
                    reading = self._ask(symbol, ends)
            except (BinanceRestError, TimeoutError) as exc:
                return LeverageFinding(
                    LEVERAGE_UNREAD,
                    symbol,
                    signed,
                    None,
                    self._now_ms(),
                    f"the leverage of {symbol} could not be read back from Binance "
                    f"({type(exc).__name__}); signed {signed}x",
                )
            if reading.value != signed:
                return LeverageFinding(
                    LEVERAGE_MISMATCH,
                    symbol,
                    signed,
                    reading.value,
                    reading.read_at_ms,
                    f"{symbol} is signed for {signed}x and the account stands at {reading.value}x",
                )
        return None

    def _ask(self, symbol: str, ends: float) -> Reading[int]:
        if self._monotonic() >= ends:
            raise TimeoutError("the leverage check ran out of time")
        return self._read(symbol)
