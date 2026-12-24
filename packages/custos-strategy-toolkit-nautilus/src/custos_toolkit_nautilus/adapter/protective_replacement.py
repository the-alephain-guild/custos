"""Where a resting protective stop may be replaced, and what the venue does with it.

A strategy-priced stop is replaced by placing the new stop first and cancelling the
old one once the venue has accepted the new one. While both rest, both are
reduce-only, so the position cannot be reversed by them; nothing is unprotected in
between. Whether that holds depends on the venue: it must accept a second
reduce-only stop while the first rests, and stop either one from opening the other
side. Only venues on which this has been shown are listed below. Elsewhere a
replacement is refused and the resting stop stays where it is.

What a venue does is not the same in a backtest, on a testnet and live, and a
strategy cannot tell which of these it runs in. Whoever runs the strategy declares
it (``NautilusTradingStrategy.declare_run_environment``). Without a declaration no
venue is registered.

A second table says where a reduce-only close is accepted while stops rest
(``REDUCE_ONLY_CLOSE_WITH_STOPS_RESTING``); it decides where ``sl_tp_mode: strategy``
may be deployed on a testnet or live venue at all.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class RunEnvironment(Enum):
    """Where orders go."""

    BACKTEST = "backtest"
    SANDBOX = "sandbox"
    TESTNET = "testnet"
    LIVE = "live"


@dataclass(frozen=True)
class RunDeclaration:
    """What the runner of a strategy says about where it runs.

    ``use_reduce_only`` is the simulated venue's own setting and is only meaningful
    in a backtest, where it decides whether reduce-only orders are enforced at all.
    """

    environment: RunEnvironment
    use_reduce_only: bool | None = None

    @classmethod
    def of(cls, environment: str, *, use_reduce_only: bool | None = None) -> RunDeclaration:
        try:
            parsed = RunEnvironment(environment)
        except ValueError:
            known = ", ".join(e.value for e in RunEnvironment)
            raise ValueError(
                f"run environment must be one of {known}, got {environment!r}"
            ) from None
        if parsed is RunEnvironment.BACKTEST and use_reduce_only is None:
            raise ValueError("a backtest must say whether its venue enforces reduce-only")
        if parsed is not RunEnvironment.BACKTEST and use_reduce_only is not None:
            raise ValueError("use_reduce_only is a simulated venue setting; only a backtest has it")
        return cls(parsed, use_reduce_only)


@dataclass(frozen=True)
class VenueKey:
    """Everything the venue's handling of reduce-only stops is known to depend on."""

    connector: str
    margin_account: bool
    hedging: bool
    environment: RunEnvironment
    use_reduce_only: bool | None = None

    def describe(self) -> str:
        account = "margin" if self.margin_account else "cash"
        mode = "hedge" if self.hedging else "one-way"
        text = (
            f"connector={self.connector} account={account} mode={mode} run={self.environment.value}"
        )
        if self.use_reduce_only is not None:
            text += f" use_reduce_only={self.use_reduce_only}"
        return text


@dataclass(frozen=True)
class VenueCapabilities:
    """What has been shown about a venue's reduce-only stops."""

    # A second reduce-only stop is accepted while the first rests, and when both
    # trigger the position is closed and not reversed.
    place_then_cancel: bool
    # A reduce-only stop for more than the position closes the position and no more.
    oversize_stop_closes_to_position: bool


_REGISTERED: dict[VenueKey, VenueCapabilities] = {
    # The simulated matching engine with reduce-only enforced: shown by
    # tests/toolkit/test_protective_slot_capabilities.py.
    VenueKey(
        connector="binance_perpetual",
        margin_account=True,
        hedging=False,
        environment=RunEnvironment.BACKTEST,
        use_reduce_only=True,
    ): VenueCapabilities(place_then_cancel=True, oversize_stop_closes_to_position=True),
    # Binance USD-M futures, cross margin, one-way: measured on 2026-12-22 by
    # scripts/binance_demo_stop_probe.py on the Binance USD-M demo venue
    # (demo-fapi.binance.com). A second reduce-only stop was accepted while the first
    # rested, the replacing stop rested and the old one was cancelled, a stop for more
    # than the position closed it to flat, a reduce-only close was accepted with both
    # stops resting, and every client id read back unchanged.
    #
    # Custos's testnet mode sends orders to testnet.binancefuture.com, not to the demo
    # host the evidence came from. The two accept the same API key and report the same
    # account state; a full probe run against the testnet host did not complete because
    # the connection kept dropping, so this row rests on the demo measurement.
    #
    # Live is not registered: nothing has been measured on the production venue, and
    # there a replacement is refused and the stop stays where it was first placed.
    VenueKey(
        connector="binance_perpetual",
        margin_account=True,
        hedging=False,
        environment=RunEnvironment.TESTNET,
    ): VenueCapabilities(place_then_cancel=True, oversize_stop_closes_to_position=True),
}


def capabilities_for(key: VenueKey) -> VenueCapabilities | None:
    """What is registered for ``key``; None when nothing has been shown for it."""
    return _REGISTERED.get(key)


# Where a reduce-only market close has been shown to be accepted while the position's
# reduce-only stops rest, together covering more than the position. A runner stopping a
# margin account sends nothing but cancels and reduce-only orders once a newer signed
# command is there, so where this has not been shown a close could be refused with the
# stops still resting. This says nothing about replacing a stop (``_REGISTERED``).
#
# A row is added only once the probe has passed in that run environment, account mode
# and order path. ``sl_tp_mode: strategy`` is refused at deployment on any testnet or live
# venue not listed here; the other modes that rest a stop on the venue start and say so.
REDUCE_ONLY_CLOSE_WITH_STOPS_RESTING: frozenset[VenueKey] = frozenset(
    {
        # Binance USD-M futures, one-way: measured on 2026-12-22 by
        # scripts/binance_demo_stop_probe.py on the Binance USD-M demo venue. With two
        # reduce-only stops resting for 0.048 against a position of 0.032, a reduce-only
        # market close of 0.032 was accepted and closed the position to flat. The same
        # caveat about the testnet host applies as for the replacement row above; live is
        # not registered.
        VenueKey(
            connector="binance_perpetual",
            margin_account=True,
            hedging=False,
            environment=RunEnvironment.TESTNET,
        ),
    }
)


def reduce_only_close_measured(key: VenueKey) -> bool:
    """Whether a reduce-only close with stops resting has been shown for ``key``."""
    return key in REDUCE_ONLY_CLOSE_WITH_STOPS_RESTING


class VenueCapabilityNotRegistered(Exception):
    """A strategy-priced stop mode was declared for a venue nothing has been measured on.

    Raised by ``declare_run_environment`` before the strategy is built into a node, so
    nothing has been sent to the venue and what rests there stays as it is.
    """

    def __init__(self, key: VenueKey) -> None:
        self.key = key
        super().__init__(
            "sl_tp_mode=strategy is not deployed on this venue: a reduce-only close with "
            f"the strategy's stops resting has not been measured there ({key.describe()})"
        )
