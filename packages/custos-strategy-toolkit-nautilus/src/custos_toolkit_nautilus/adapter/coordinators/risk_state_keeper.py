"""Keeps the risk state in step with its file (``adapter.risk_state_file``).

Where whoever runs the strategy declared a directory (testnet and live), the state is read
at the start and written whenever it changed. What
cannot be read is not guessed at: the strategy starts with new risk stopped, manages what is
open, and leaves the file as it is until somebody resets the peak. The same goes for a file
that was written once and is gone, for one that measured another account (capital mode or
quote currency), and for a first start that finds a position open: something was traded before, and how it went is not known. Only a
first start with nothing open begins from what the account is worth.

A write that fails keeps new risk out until one succeeds; it is tried again on every bar.
Without a directory nothing is kept: every start begins anew. A backtest and the sandbox
keep nothing else either; on testnet and live that is said when the strategy starts. Where
whoever runs it said that the state has to be kept, a missing directory stops new risk.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from nautilus_trader.common import LogColor

from custos_toolkit_nautilus.adapter.protective_checkpoint import (
    CheckpointDirectory,
    CheckpointError,
    CheckpointLock,
    read_checkpoint_file,
    write_checkpoint_file,
)
from custos_toolkit_nautilus.adapter.protective_replacement import RunEnvironment
from custos_toolkit_nautilus.adapter.risk_state_file import (
    RISK_STATE_LOCK_NAME,
    RISK_STATE_NAME,
    PeakReset,
    RiskStateRecord,
    RiskStateUnreadable,
    decode_risk_state,
    encode_risk_state,
)

if TYPE_CHECKING:
    from custos_toolkit_nautilus.adapter.trading_strategy import NautilusTradingStrategy

_KEPT_ACROSS_RESTARTS = frozenset({RunEnvironment.TESTNET, RunEnvironment.LIVE})


def _write(directory: CheckpointDirectory, data: bytes) -> None:
    write_checkpoint_file(directory, data, name=RISK_STATE_NAME)


class RiskStateKeeper:
    def __init__(self, strategy: NautilusTradingStrategy) -> None:
        self._strategy = strategy
        self.writer: Callable[[CheckpointDirectory, bytes], None] = _write
        self._directory: CheckpointDirectory | None = None
        self._lock: CheckpointLock | None = None
        self._saved: RiskStateRecord | None = None
        # Whether what was found at the start may be written over.
        self._writable = False
        self._write_failed = False

    @property
    def keeps(self) -> bool:
        """Whether this run's risk state is kept over a restart."""
        return self._strategy._checkpoint_directory is not None

    @property
    def write_failed(self) -> bool:
        """Whether the state has changed since it was last written, for want of a write."""
        return self._write_failed

    def open(self) -> tuple[Mapping[str, str] | None, str]:
        """The state to go on from, if there is one, and why new risk has to stay out until
        somebody looked, if so. Never raises: a start that failed would leave what is open
        without its stops."""
        self.close()
        self._saved, self._writable, self._write_failed = None, False, False
        if not self.keeps:
            if self._strategy._kept_risk_state_required:
                return None, "risk state cannot be kept: no directory was declared"
            declaration = self._strategy._run_declaration
            if declaration is not None and declaration.environment in _KEPT_ACROSS_RESTARTS:
                self._strategy.log.warning(
                    "[RISK] No directory was declared to keep the risk state in: a restart "
                    "forgets the peak, the day's loss and a drawdown stop"
                )
            return None, ""
        try:
            data = self._read()
            found = None if data is None else decode_risk_state(data)
            if found is not None:
                self._require_same_account(found)
        except (OSError, CheckpointError, RiskStateUnreadable) as error:
            return None, f"risk state unreadable: {error}"
        if found is not None:
            self._saved, self._writable = found, True
            return found.state, ""
        if self._lock is not None and self._lock.marked:
            return None, "risk state unreadable: the file written before is gone"
        if self._strategy._earlier_run_declared:
            return None, "risk state unreadable: this deployment ran before and kept none"
        if self._position_open():
            return None, "risk state unknown: a position is open and no state was kept"
        self._writable = True
        return None, ""

    def _read(self) -> bytes | None:
        path = self._strategy._checkpoint_directory
        if path is None:
            raise CheckpointError("no directory was declared")
        self._directory = CheckpointDirectory.open(path)
        self._lock = CheckpointLock.acquire(self._directory, name=RISK_STATE_LOCK_NAME)
        return read_checkpoint_file(self._directory, name=RISK_STATE_NAME)

    def _require_same_account(self, found: RiskStateRecord) -> None:
        mode, currency = self._account()
        if (found.capital_mode, found.currency) != (mode, currency):
            raise RiskStateUnreadable(
                f"it measured {found.capital_mode} capital in {found.currency}, "
                f"and this run has {mode} capital in {currency}"
            )

    def _account(self) -> tuple[str, str]:
        config = self._strategy.config
        pairs = config.trading.pairs
        return config.position.capital_mode, pairs[0].rsplit("-", 1)[-1] if pairs else ""

    def _position_open(self) -> bool:
        s = self._strategy
        return any(
            s.cache.positions_open(instrument_id=s._derive_instrument_id_for_pair(pair))
            for pair in s.config.trading.pairs
        )

    def _record(
        self, state: Mapping[str, str], resets: tuple[PeakReset, ...] = ()
    ) -> RiskStateRecord:
        mode, currency = self._account()
        earlier = self._saved.resets if self._saved is not None else ()
        return RiskStateRecord(mode, currency, dict(state), earlier + resets)

    def save(self, state: Mapping[str, str]) -> None:
        """Write the state if it changed. A failure is kept in ``write_failed``."""
        if not self._writable:
            return
        record = self._record(state)
        if record == self._saved:
            self._write_failed = False
            return
        try:
            self._commit(record)
        except (OSError, CheckpointError) as error:
            if not self._write_failed:
                self._strategy.log.error(
                    f"[RISK] The risk state cannot be written ({error}); no new risk is taken "
                    "until it is",
                    color=LogColor.RED,
                )
            self._write_failed = True
            return
        self._write_failed = False

    def replace(self, state: Mapping[str, str], reset: PeakReset) -> None:
        """Write a state somebody decided on, over whatever was there. Raises if it cannot
        be written: then nothing was decided."""
        if not self.keeps:
            if self._strategy._kept_risk_state_required:
                raise CheckpointError("no directory was declared")
            return
        if self._lock is None:
            # The start got no hold of the directory, or of its lock.
            self._read()
        self._commit(self._record(state, (reset,)))
        self._writable, self._write_failed = True, False

    def _commit(self, record: RiskStateRecord) -> None:
        if self._directory is None or self._lock is None:
            raise CheckpointError("the risk state directory is not held")
        self.writer(self._directory, encode_risk_state(record))
        self._saved = record
        self._lock.mark()

    def close(self) -> None:
        """Let go of the directory and its lock."""
        if self._lock is not None:
            self._lock.release()
            self._lock = None
        if self._directory is not None:
            self._directory.close()
            self._directory = None
