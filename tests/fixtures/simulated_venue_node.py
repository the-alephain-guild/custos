"""A stand-in for the host's LiveNode over a venue that outlives it.

One BacktestEngine is the venue: it keeps positions and resting orders, with their client
order ids, from one deployment of a strategy to the next, which is what a cache rebuilt
from a real venue has after a restart. Every node built adds the strategy it is given,
starts it and stops it through NautilusTrader's own trader, so the strategy's callbacks and
its disposal are the engine's.

The market moves when a test says so (``bar``) or, with ``quiet`` false, by itself: while a
node runs, unchanged quotes keep coming, on which the venue answers what it was sent.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal

from nautilus_trader.backtest import BacktestEngine
from nautilus_trader.config import BacktestEngineConfig, LoggerConfig
from nautilus_trader.execution import StaticLatencyModel
from nautilus_trader.live import NodeState
from nautilus_trader.model import (
    AccountType,
    AggressorSide,
    Bar,
    BarType,
    Money,
    OmsType,
    Price,
    Quantity,
    QuoteTick,
    TradeId,
    TradeTick,
)
from nautilus_trader.trading import Controller, ImportableControllerConfig

from tests.fixtures.fake_live_node import FakeBuilder

_HOUR_NS = 3_600_000_000_000
_SECOND_NS = 1_000_000_000


class _VenueController(Controller):
    """What starts and stops strategies while the engine runs. NautilusTrader makes it from
    its import path, so the instance is picked up here."""

    made: list = []

    def __new__(cls, _config: object = None):
        return super().__new__(cls)

    def __init__(self, _config: object = None) -> None:
        super().__init__()
        _VenueController.made.append(self)


class SimulatedVenue:
    """The engine, its clock and its price."""

    def __init__(
        self, instrument, venue, currency, *, price: str = "100", answers_after_secs: int = 0
    ) -> None:
        _VenueController.made.clear()
        self.engine = BacktestEngine(
            BacktestEngineConfig(
                logging=LoggerConfig(bypass_logging=True),
                run_analysis=False,
                controller=ImportableControllerConfig(
                    f"{__name__}:_VenueController", "nautilus_trader.common:DataActorConfig", {}
                ),
            )
        )
        self.engine.add_venue(
            venue,
            OmsType.NETTING,
            AccountType.MARGIN,
            base_currency=currency,
            starting_balances=[Money(1_000_000, currency)],
            # Until then what was sent is on its way: submitted, and not open.
            latency_model=StaticLatencyModel(base_latency_nanos=answers_after_secs * _SECOND_NS)
            if answers_after_secs
            else None,
        )
        self.engine.add_instrument(instrument)
        self.controller = _VenueController.made.pop()
        self.instrument = instrument
        self.price = price
        self.quiet = False
        # Why the next start is not made at all: a reconciliation that failed.
        self.reconciliation_error: Exception | None = None
        # While set, a run that starts gets no further than connecting: it has read nothing
        # of the venue, its cache is empty and its strategy is not started.
        self.connecting = False
        # What ends the run that is on, by itself, at its next step.
        self.run_error: Exception | None = None
        self.builders: list[_Builder] = []
        self._now = _HOUR_NS
        self._ticks = 0
        self.tick()

    @property
    def cache(self):
        return self.engine.cache

    def tick(self, price: str | None = None, *, size: int = 1_000) -> None:
        """One second passes, at ``price`` if it moves, with ``size`` to trade against."""
        self.price = price or self.price
        self._now += _SECOND_NS
        self._run(self._ticks_at(self.price, self._now, size))

    def bar(self, bar_type: BarType, ohlc: tuple[str, str, str, str] | None = None) -> None:
        """The next hour's bar, after the prices it summarises."""
        opened, high, low, closed = ohlc or (self.price,) * 4
        end = (self._now // _HOUR_NS + 1) * _HOUR_NS
        data: list = []
        for step, price in enumerate((opened, high, low, closed)):
            data += self._ticks_at(price, end - (4 - step) * 1_000)
        data.append(
            Bar(
                bar_type,
                *(Price.from_str(p) for p in (opened, high, low, closed)),
                Quantity.from_int(1_000_000),
                end,
                end,
            )
        )
        self._now, self.price = end, closed
        self._run(data)

    def _ticks_at(self, price: str, ts: int, size: int = 1_000) -> list:
        at, size = self.instrument.make_price(Decimal(price)), self.instrument.make_qty(size)
        self._ticks += 1
        return [
            QuoteTick(self.instrument.id, at, at, size, size, ts, ts),
            TradeTick(
                self.instrument.id,
                at,
                size,
                AggressorSide.NO_AGGRESSOR,
                TradeId(str(self._ticks)),
                ts,
                ts,
            ),
        ]

    def _run(self, data: list) -> None:
        self.engine.clear_data()
        self.engine.add_data(data)
        self.engine.run(streaming=True)

    def close(self) -> None:
        self.engine.end()
        self.engine.dispose()

    def node_type(self) -> type:
        """What the host is given for LiveNode."""
        venue = self

        class _NodeType:
            @staticmethod
            def builder(name, trader_id, environment) -> _Builder:
                venue.builders.append(_Builder(name, trader_id, environment, venue))
                return venue.builders[-1]

        return _NodeType


class _Builder(FakeBuilder):
    def __init__(self, name, trader_id, environment, venue: SimulatedVenue) -> None:
        super().__init__(name, trader_id, environment)
        self._venue = venue

    def build(self) -> _Node:
        return _Node(self._venue)


class _Handle:
    def __init__(self) -> None:
        self.state = NodeState.IDLE
        self.stopping = asyncio.Event()

    def stop(self) -> None:
        self.stopping.set()


class _RunCache:
    """The cache of one run, which holds nothing until its reconciliation has read the venue."""

    _READS = ("positions_open", "orders_open", "orders_inflight", "orders_emulated")

    def __init__(self, cache) -> None:
        self._cache = cache
        self.reconciled = False

    def __getattr__(self, name: str):
        if name in self._READS and not self.reconciled:
            return lambda *_args, **_kwargs: []
        return getattr(self._cache, name)


class _Node:
    """One run of one strategy at the venue. However it ends, stopped, failed or cancelled,
    the strategy is stopped with it, as NautilusTrader stops its trader. A stop asked for
    before the reconciliation ends the run without its strategy having been started."""

    def __init__(self, venue: SimulatedVenue) -> None:
        self._venue = venue
        self._handle = _Handle()
        self._strategy = None
        self.cache = _RunCache(venue.cache) if venue.connecting else venue.cache
        self.portfolio = venue.engine.portfolio
        self.disposals = 0

    @property
    def disposed(self) -> bool:
        return self.disposals > 0

    def handle(self) -> _Handle:
        return self._handle

    def add_strategy(self, strategy) -> None:
        self._venue.engine.add_strategy(strategy)
        self._strategy = strategy

    async def run_async(self) -> None:
        venue, strategy_id = self._venue, self._strategy.strategy_id
        self._handle.state = NodeState.STARTING
        try:
            while venue.connecting:
                if self._handle.stopping.is_set():
                    return
                if venue.run_error is not None:
                    error, venue.run_error = venue.run_error, None
                    raise error
                await asyncio.sleep(0)
            if venue.reconciliation_error is not None:
                raise venue.reconciliation_error
            if isinstance(self.cache, _RunCache):
                self.cache.reconciled = True
            try:
                venue.controller.start_strategy(strategy_id)
            except BaseException:
                venue.controller.stop_strategy(strategy_id)
                raise
            self._handle.state = NodeState.RUNNING
            try:
                while not self._handle.stopping.is_set():
                    if venue.run_error is not None:
                        error, venue.run_error = venue.run_error, None
                        raise error
                    if not venue.quiet:
                        venue.tick()
                    await asyncio.sleep(0)
            finally:
                venue.controller.stop_strategy(strategy_id)
                venue.tick()
        finally:
            self._handle.state = NodeState.STOPPED

    def dispose(self) -> None:
        if self._strategy is not None and not self.disposed:
            self._venue.controller.remove_strategy(self._strategy.strategy_id)
        self.disposals += 1
