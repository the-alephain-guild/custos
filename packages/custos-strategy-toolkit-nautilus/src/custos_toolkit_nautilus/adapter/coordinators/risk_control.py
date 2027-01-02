"""Risk control component.

Holds the RiskController lifecycle: building the controller seeded with current
equity (on_start), the per-bar reading of what the account is worth, the
risk-limit gate of a candidate entry (drawdown / daily-loss / peak), and the reset
of the peak. Injects a strategy reference and reaches ``config`` / ``log`` /
``_risk_controller`` / ``_last_risk_reason`` plus the equity getters
``_get_effective_capital`` / ``_get_risk_equity`` through it.

``on_start`` delegates ``init_risk_controls``; the ``_process_bar`` pipeline delegates
the gate to ``check_risk_limits``. The ``risk_controller`` accessor stays on the
strategy (subclass-facing public contract). What outlives a restart is written and
read by ``coordinators.risk_state_keeper``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, cast

import msgspec
from nautilus_trader.common import LogColor
from custos_toolkit.risk import RiskController

from custos_toolkit_nautilus.adapter.coordinators.risk_state_keeper import RiskStateKeeper
from custos_toolkit_nautilus.adapter.protective_checkpoint import CheckpointError
from custos_toolkit_nautilus.adapter.risk_state_file import PeakReset, RiskStateUnreadable

if TYPE_CHECKING:
    from custos_toolkit_nautilus.adapter.trading_strategy import NautilusTradingStrategy

_NOTE_LIMIT = 500


class PeakResetRefused(Exception):
    """The peak was not reset, and nothing changed. ``code`` says why."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code


@dataclass(frozen=True)
class PeakResetPreview:
    """What a reset of the peak would do, for whoever has to confirm it."""

    stopped_for: str
    peak_before: Decimal
    equity: Decimal
    drawdown: Decimal
    # Whether the reset lets new risk in only from the next day on.
    waits_for_next_day: bool


class RiskControlCoordinator:
    """RiskController lifecycle (build on_start, per-bar risk-limit gate).

    Dependencies are reached through ``self._strategy``.
    """

    def __init__(self, strategy: NautilusTradingStrategy) -> None:
        self._strategy = strategy
        self.keeper = RiskStateKeeper(strategy)

    def init_risk_controls(self) -> None:
        """Initialize risk controls with current equity."""
        s = self._strategy
        # Baseline seeds the RiskController: fixed_capital uses it as the drawdown
        # denominator (config constant), compound uses it as the initial peak seed.
        baseline_capital = s._get_effective_capital()

        # Initialize RiskController with actual equity (not config value)
        pos_config = s.config.position
        controller = s._risk_controller = RiskController(
            config=msgspec.structs.asdict(s.config.risk.global_risk),
            initial_capital=baseline_capital,
            capital_mode=pos_config.capital_mode,
        )
        # Peak tracks mark-to-market risk equity, not free balance.
        equity = s._get_risk_equity()
        if s._equity_provider.is_risk_equity_reliable():
            controller.update_peak_equity(equity)
        else:
            # What stands in for an account not read yet may be the configured capital. As a
            # peak it would show a fall that never happened, and that stops new risk for good.
            controller.forget_peak()

        # Restore what the last run spent. This happens here, at construction,
        # rather than in the snapshot application path: that path only runs when
        # warmup mode is "snapshot", so risk state would otherwise depend on
        # whether indicator warmup acceleration happens to be configured. It also
        # has to be in place before the first admission decision -- a restart that
        # resumed with a fresh daily budget would hand back a loss limit the
        # previous run had already spent.
        kept, stop_reason = self.keeper.open()
        snapshot = s._loaded_snapshot
        source = "its file"
        if kept is None and not self.keeper.keeps and snapshot:
            kept, source = cast(Mapping[str, str], snapshot.get("risk") or {}), "snapshot"
        if kept:
            controller.restore_state(kept)
            s.log.info(
                f"Risk state restored from {source}: peak_equity={controller.peak_equity}, "
                f"session_pnl={controller.session_pnl}",
                color=LogColor.YELLOW,
            )
        if stop_reason:
            controller.stop_new_risk(stop_reason, equity, s.clock.timestamp_ns())
        if controller.drawdown_stop is not None:
            self._announce_stop()
        self.save()

    def observe_equity(self) -> None:
        """Read what the account is worth; raise the peak to it or stop new risk by it.

        The reading comes first and its reliability is asked afterwards: judged by the
        reading before it, one unreliable reading would hold back every one that follows.
        Only a reliable one counts. The peak only ever rises, so an unpriced position
        reading high would set a number the account never had, and a stop after the maximum
        drawdown is not lifted by the next good reading either."""
        s = self._strategy
        controller = s._risk_controller
        if controller is None:
            return
        equity = s._get_risk_equity()
        if s._equity_provider.is_risk_equity_reliable():
            before = controller.drawdown_stop
            controller.observe_equity(equity, s.clock.timestamp_ns())
            if before is None and controller.drawdown_stop is not None:
                self._announce_stop()
        self.save()

    def _announce_stop(self) -> None:
        s = self._strategy
        stop = cast(RiskController, s._risk_controller).drawdown_stop
        if stop is None:
            return
        at = datetime.fromtimestamp(stop.at_ns / 1_000_000_000, tz=UTC).isoformat()
        s.log.error(
            f"[RISK] No new position is opened since {at}: {stop.reason} "
            f"(peak_equity={stop.peak_equity}, equity={stop.equity}). Open positions are "
            "managed as before. Only a reset of the peak ends this",
            color=LogColor.RED,
        )

    def save(self) -> None:
        """Write the risk state where it is kept, if it changed."""
        controller = self._strategy._risk_controller
        if controller is not None:
            self.keeper.save(controller.export_state())

    def check_risk_limits(self, current_ts: int = 0) -> bool:
        """Check all risk limits. Returns True if trading allowed."""
        s = self._strategy
        equity = s._get_risk_equity()
        controller = s._risk_controller
        if controller is None:
            s.log.error("Risk controller unavailable; blocking trading")
            return False
        # The peak is not raised here. This is the admission check, and it is reached only
        # when there is a candidate entry whose direction is allowed -- a tempo that has
        # nothing to do with when the market prints a high. The baseline is observed
        # on every bar instead, in _on_bar_risk_hygiene.
        before = controller.drawdown_stop
        allowed, reason = controller.check_limits(
            equity, current_ts, reliable=s._equity_provider.is_risk_equity_reliable()
        )
        if before is None and controller.drawdown_stop is not None:
            self._announce_stop()
        # A pause this check began has to be on disk before anything goes on.
        self.save()
        if allowed and self.keeper.write_failed:
            allowed, reason = False, "The risk state cannot be written"
        if not allowed:
            if reason != s._last_risk_reason:
                s.log.warning(f"Risk limit: {reason}")
                s._last_risk_reason = reason
        else:
            s._last_risk_reason = ""
        return allowed

    def preview_reset(self) -> PeakResetPreview:
        """What a reset would do now. Raises ``PeakResetRefused`` where it would."""
        s = self._strategy
        controller = s._risk_controller
        if controller is None:
            raise PeakResetRefused("not_started", "the strategy has not started")
        stop = controller.drawdown_stop
        if stop is None:
            raise PeakResetRefused("not_stopped", "no drawdown stop is in force")
        if controller.capital_mode != "compound":
            raise PeakResetRefused(
                "fixed_capital_unsupported",
                "the drawdown is measured from the configured capital, not from a peak",
            )
        equity = s._get_risk_equity()
        if not s._equity_provider.is_risk_equity_reliable():
            raise PeakResetRefused("equity_unreliable", "what the account is worth is not known")
        return PeakResetPreview(
            stopped_for=stop.reason,
            peak_before=controller.peak_equity,
            equity=equity,
            drawdown=controller.drawdown_at(equity),
            waits_for_next_day=stop.reason != "max_drawdown",
        )

    def reset_peak(self, operator: str, reason: str) -> PeakResetPreview:
        """Reset the peak to what the account is worth now; see the strategy's
        ``reset_drawdown_peak``. The file is written first: memory follows only if it was."""
        for name, note in (("operator", operator), ("reason", reason)):
            if not note.strip() or len(note) > _NOTE_LIMIT:
                raise PeakResetRefused("note_missing", f"{name} must be 1 to {_NOTE_LIMIT} long")
        s = self._strategy
        done = self.preview_reset()
        controller = cast(RiskController, s._risk_controller)
        now_ns = s.clock.timestamp_ns()
        state = controller.state_with_new_peak(done.equity, now_ns)
        entry = PeakReset(
            at=datetime.fromtimestamp(now_ns / 1_000_000_000, tz=UTC).isoformat(),
            operator=operator,
            reason=reason,
            stopped_for=done.stopped_for,
            peak_before=str(done.peak_before),
            equity=str(done.equity),
        )
        try:
            self.keeper.replace(state, entry)
        except (OSError, CheckpointError, RiskStateUnreadable) as error:
            raise PeakResetRefused("not_written", str(error)) from error
        controller.restore_state(state)
        s._last_risk_reason = ""
        s.log.warning(
            f"[RISK] The peak was reset by {operator} ({reason}): {done.peak_before} -> "
            f"{done.equity}, stopped for: {done.stopped_for}",
            color=LogColor.YELLOW,
        )
        return done
