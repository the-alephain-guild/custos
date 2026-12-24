"""A short on a cash account, which there cannot be.

A cash account sells what it holds and nothing else. The engine shows a short there all the
same when coins are sold that it had no position for: it knows none of those held before a
start, and books the sale of them, by a stop left resting or by hand, as one that opens a
position. The coins are gone and nothing is owed.

Taken for a real one it would be bought back: by a stop above the price, by a take profit, by
whoever closes positions, and by the next entry on top of its own size. So for this strategy
such a position is none:

- No buy of the instrument goes out, whoever asks, and this strategy's own that rest are
  cancelled at the next bar. A buy would only settle the engine's short, and the coins would
  lie there without a position and without a stop. A strategy built on the core class alone
  may count by the account's balance, where such a buy is an ordinary one: there only the
  closes are not sent.
- It gets no stop and no take profit, and it is not closed. The strategy's other orders stay as
  they are.
- Entries wait, and it is said, at once and every hour.

It ends when the engine shows no short any more. Nothing here can bring that about: the account
is looked at, what is left is sold or kept by hand, and the strategy is started again. A start
takes the positions from the account, which has no short.
"""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING, NamedTuple, cast

from nautilus_trader.common import LogColor
from nautilus_trader.model import InstrumentId, OrderSide

from custos_toolkit_nautilus.adapter.strategy_core import is_false_spot_short

if TYPE_CHECKING:
    from custos_toolkit_nautilus.adapter.runtime_types import Position
    from custos_toolkit_nautilus.adapter.trading_strategy import NautilusTradingStrategy

SAY_EVERY_NS = 3_600 * 1_000_000_000


class FalseSpotShort(NamedTuple):
    """A short the engine shows on a cash account."""

    instrument_id: str
    quantity: Decimal
    since_ns: int


class SpotShorts:
    def __init__(self, strategy: NautilusTradingStrategy) -> None:
        self._strategy = strategy
        # When it was last said, by instrument.
        self._said_ns: dict[InstrumentId, int] = {}

    def is_false(self, position: Position) -> bool:
        return is_false_spot_short(self._strategy.cache, position)

    def at(self, instrument_id: InstrumentId) -> Position | None:
        """The one on this instrument, if there is one. It is said when it is found."""
        found: list[Position] = self._strategy.cache.positions_open(instrument_id=instrument_id)
        for position in found:
            if self.is_false(position):
                self._say(position)
                return position
        self._said_ns.pop(instrument_id, None)
        return None

    def refuses(self, order: object) -> bool:
        """Whether ``order`` buys an instrument the engine shows such a short on."""
        if getattr(order, "side", None) != OrderSide.BUY:
            return False
        instrument_id = cast(InstrumentId, getattr(order, "instrument_id", None))
        if self.at(instrument_id) is None:
            return False
        self._strategy.log.error(
            f"[{instrument_id}] spot_buy_refused: "
            f"{getattr(order, 'client_order_id', '')} would only settle a short that is not "
            "there, and its coins would have no position and no stop",
            color=LogColor.RED,
        )
        return True

    def report(self) -> tuple[FalseSpotShort, ...]:
        """Those there are now. Reads only."""
        return tuple(
            FalseSpotShort(
                str(position.instrument_id),
                Decimal(str(position.quantity)),
                int(position.ts_opened),
            )
            for instrument_id in self._strategy._contexts
            for position in self._strategy.cache.positions_open(instrument_id=instrument_id)
            if self.is_false(position)
        )

    def _say(self, position: Position) -> None:
        now_ns = self._strategy.clock.timestamp_ns()
        said_ns = self._said_ns.get(position.instrument_id)
        if said_ns is not None and now_ns - said_ns < SAY_EVERY_NS:
            return
        self._said_ns[position.instrument_id] = now_ns
        self._strategy.log.error(
            f"[{position.instrument_id}] false_spot_short quantity={position.quantity}: coins "
            "were sold that the engine had no position for, and a cash account has no short. "
            "Nothing is bought back and no entry goes out. Look at the account, then start the "
            "strategy again",
            color=LogColor.RED,
        )
