"""The stop after the maximum drawdown stays, and a restart takes the risk state over.

Every run here is the real strategy on the simulated exchange. A restart is a second
strategy on the same directory: what the first one knew reaches it by the file alone.
The account holds a million; one entry is six coins at 100. ``max_drawdown`` is five
USDT, so the account is stopped by a fall to 99 and not yet out by the stop loss at 98.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path

import pytest

pytest.importorskip("nautilus_trader")

from custos_toolkit.config import load_config  # noqa: E402
from custos_toolkit_nautilus.adapter.coordinators.equity_provider import (  # noqa: E402
    EquityProvider,
)
from custos_toolkit_nautilus.adapter.coordinators.risk_control import (  # noqa: E402
    PeakResetRefused,
)
from custos_toolkit_nautilus.adapter.protective_checkpoint import CheckpointLock  # noqa: E402
from custos_toolkit_nautilus.adapter.risk_state_file import (  # noqa: E402
    RISK_STATE_LOCK_NAME,
    RISK_STATE_NAME,
    decode_risk_state,
    encode_risk_state,
)
from custos_toolkit_nautilus.adapter.trading_config import (  # noqa: E402
    NautilusTradingStrategyConfig,
    build_nautilus_base_config,
)

from tests.toolkit.test_protective_checkpoint_on_engine import _engine, _private  # noqa: E402
from tests.toolkit.test_protective_slots_on_engine import (  # noqa: E402
    _HOUR_NS,
    _config,
    _enter,
    _exit,
    _Scripted,
)

_FLAT = ("100", "100", "100", "100")
_FALL = ("100", "100", "99", "99")
_LIMIT = "0.000005"


@dataclass
class _Ran:
    strategy: _Scripted
    entries: int
    net: Decimal
    directory: Path

    @property
    def stop(self) -> str:
        found = self.strategy.drawdown_stop
        return "" if found is None else found.reason

    @property
    def saved(self) -> dict[str, str]:
        return dict(decode_risk_state((self.directory / RISK_STATE_NAME).read_bytes()).state)


def _run(
    tmp_path: Path,
    script,
    *,
    bars=(),
    directory: Path | None = None,
    limits: str = f"    max_drawdown:\n      value: {_LIMIT}\n",
    prepare: Callable[[_Scripted], None] = lambda _s: None,
    count: int = 8,
) -> _Ran:
    """Run the script; ``bars`` replaces single bars by their script index."""
    _config(tmp_path)
    path = tmp_path / "config.yaml"
    text = path.read_text(encoding="utf-8").replace("value: strategy", "value: exchange")
    path.write_text(text.replace("risk:\n", f"risk:\n  global:\n{limits}"), encoding="utf-8")
    config = NautilusTradingStrategyConfig(**build_nautilus_base_config(load_config(path)))
    strategy = _Scripted(config, script, {})
    if directory is not None:
        strategy.declare_run_environment("testnet")
        strategy.declare_checkpoint_directory(directory)
    prepare(strategy)
    data = [_FLAT] * count
    for index, bar in bars:
        data[index] = bar
    engine = _engine(strategy, data)
    try:
        engine.run()
        entries = [o for o in engine.cache.orders() if not o.is_reduce_only and o.is_closed]
        net = sum((p.signed_qty for p in engine.cache.positions_open()), 0)
    finally:
        engine.dispose()
    return _Ran(strategy, len(entries), Decimal(str(net)), directory or tmp_path)


@pytest.fixture
def kept(tmp_path) -> Path:
    return _private(tmp_path.resolve() / "state")


_TWO_ENTRIES = {0: _enter("600"), 3: _exit(), 5: _enter("600")}


# ---- the stop -------------------------------------------------------------------------


def test_the_account_enters_twice_when_it_did_not_fall(tmp_path) -> None:
    ran = _run(tmp_path, _TWO_ENTRIES)
    assert (ran.entries, ran.stop) == (2, "")


def test_a_fall_during_a_hold_stops_entries_and_the_recovery_does_not_lift_it(tmp_path) -> None:
    """The position fell with no entry signal anywhere near, and was back at its price when
    the next one came. The exit went through all the same. A backtest shows it afterwards."""
    ran = _run(tmp_path, _TWO_ENTRIES, bars=[(1, _FALL)])
    assert (ran.entries, ran.net) == (1, Decimal(0))
    stop = ran.strategy.drawdown_stop
    assert stop is not None
    assert stop.reason == "max_drawdown"
    assert stop.at_ns == 3 * _HOUR_NS
    assert Decimal(5) < stop.peak_equity - stop.equity < Decimal(7)


def test_the_stop_is_there_after_a_restart(tmp_path, kept) -> None:
    fell = _run(tmp_path, _TWO_ENTRIES, bars=[(1, _FALL)], directory=kept)
    again = _run(tmp_path, {0: _enter("600")}, directory=kept)
    assert again.entries == 0
    assert again.strategy.drawdown_stop == fell.strategy.drawdown_stop


def test_the_stop_is_on_disk_on_the_bar_that_began_it(tmp_path, kept) -> None:
    seen: list[str] = []

    def look(_s, _ctx, _bar) -> None:
        document = decode_risk_state((kept / RISK_STATE_NAME).read_bytes())
        seen.append(document.state["stop_reason"])

    _run(tmp_path, {0: _enter("600"), 1: look}, bars=[(1, _FALL)], directory=kept)
    assert seen == ["max_drawdown"]


# ---- the rest of the state ------------------------------------------------------------


def _loses(s, ctx, bar):
    return _exit()(s, ctx, bar)


_LOSE = {0: _enter("600"), 1: _loses}


@pytest.mark.parametrize(
    "limits",
    [
        "    max_daily_loss:\n      value: 0.000005\n    max_drawdown:\n      value: 0\n",
        "    consecutive_loss_pause:\n      value: 1\n    max_drawdown:\n      value: 0\n",
    ],
    ids=["the day's loss", "losses in a row"],
)
def test_what_stopped_the_day_stops_it_after_a_restart(tmp_path, kept, limits) -> None:
    lost = _run(tmp_path, _LOSE, bars=[(1, _FALL)], directory=kept, limits=limits, count=3)
    assert lost.entries == 1
    assert Decimal(lost.saved["session_pnl"]) < -5
    # The clock of a second run starts at the same day's beginning.
    again = _run(tmp_path, {0: _enter("600")}, directory=kept, limits=limits)
    assert again.entries == 0
    # Without the file the same run enters.
    assert _run(tmp_path, {0: _enter("600")}, limits=limits).entries == 1


def test_a_pause_and_the_peak_are_taken_over(tmp_path, kept) -> None:
    limits = "    consecutive_loss_pause:\n      value: 1\n"
    script = {**_LOSE, 3: _enter("600")}
    first = _run(tmp_path, script, bars=[(1, _FALL)], directory=kept, limits=limits)
    assert int(first.saved["paused_until"]) == 24 * _HOUR_NS
    second = _run(tmp_path, {}, directory=kept, limits=limits)
    assert second.saved["paused_until"] == first.saved["paused_until"]
    # The account of the second run holds the full million again; the peak was that too.
    assert second.saved["peak_equity"] == first.saved["peak_equity"]


def test_a_loss_is_on_disk_when_its_close_is_handled(tmp_path, kept, monkeypatch) -> None:
    """Not first on the next bar: a crash in between would hand the loss back."""
    seen: list[str] = []

    def look(_self, _ctx, _pnl) -> None:
        document = decode_risk_state((kept / RISK_STATE_NAME).read_bytes())
        seen.append(document.state["consecutive_losses"])

    monkeypatch.setattr(_Scripted, "on_trade_closed", look)
    _run(tmp_path, _LOSE, bars=[(1, _FALL)], directory=kept)
    assert seen == ["1"]


def test_what_stands_in_for_an_account_not_read_yet_is_no_peak(tmp_path, monkeypatch) -> None:
    """The configured capital stood in, a thousand times what the account holds."""
    real, readings = EquityProvider.get_risk_equity, iter([True])

    def read(self):
        if next(readings, False):
            self._risk_equity_reliable = False
            return Decimal(1_000_000_000)
        return real(self)

    monkeypatch.setattr(EquityProvider, "get_risk_equity", read)
    ran = _run(tmp_path, {0: _enter("600")})
    assert (ran.entries, ran.stop) == (1, "")


def test_a_snapshot_does_not_go_over_the_file(tmp_path, kept) -> None:
    """The snapshot is written at a stop, the file on every change."""
    fell = _run(tmp_path, _TWO_ENTRIES, bars=[(1, _FALL)], directory=kept)
    older = {**fell.saved, "stop_reason": ""}

    def act(s, *_) -> None:
        s._loaded_snapshot = {"risk": older}
        s._snapshot_coordinator._restore_risk_state(s._loaded_snapshot)

    def prepare(s) -> None:
        s._loaded_snapshot = {"risk": older}

    ran = _run(tmp_path, {0: act, 1: _enter("600")}, directory=kept, prepare=prepare)
    assert (ran.entries, ran.stop) == (0, "max_drawdown")


# ---- a state that cannot be taken over ------------------------------------------------


def _cut(path: Path) -> None:
    path.write_bytes(path.read_bytes()[:-40])


def _another_number(path: Path) -> None:
    path.write_text(path.read_text().replace('"peak_equity": "1', '"peak_equity": "0'))


def _another_version(path: Path) -> None:
    path.write_text(json.dumps(json.loads(path.read_text()) | {"format": 2}))


def _another_capital(path: Path) -> None:
    found = decode_risk_state(path.read_bytes())
    path.write_bytes(encode_risk_state(replace(found, capital_mode="fixed_capital")))


def _another_currency(path: Path) -> None:
    found = decode_risk_state(path.read_bytes())
    path.write_bytes(encode_risk_state(replace(found, currency="USDC")))


@pytest.mark.parametrize(
    "spoil",
    [
        _cut,
        _another_number,
        _another_version,
        _another_capital,
        _another_currency,
        Path.unlink,
        lambda path: path.chmod(0o666),
        lambda path: (path.unlink(), path.mkdir()),
    ],
    ids="cut number version capital currency gone writable directory".split(),
)
def test_a_state_that_cannot_be_taken_over_stops_entries_and_stays_as_it_is(
    tmp_path, kept, spoil
) -> None:
    _run(tmp_path, {}, directory=kept)
    path = kept / RISK_STATE_NAME
    spoil(path)
    found = path.read_bytes() if path.is_file() else None
    ran = _run(tmp_path, {0: _enter("600")}, directory=kept)
    assert ran.entries == 0
    assert ran.stop.startswith("risk state unreadable")
    assert (path.read_bytes() if path.is_file() else None) == found


def test_a_file_held_by_another_run_stops_entries_and_not_the_start(tmp_path, kept) -> None:
    other = CheckpointLock.acquire(kept, name=RISK_STATE_LOCK_NAME)
    try:
        ran = _run(tmp_path, {0: _enter("600")}, directory=kept)
    finally:
        other.release()
    assert ran.entries == 0
    assert "held by another writer" in ran.stop
    assert not (kept / RISK_STATE_NAME).exists()


def test_a_new_deployment_enters_from_its_first_start(tmp_path, kept) -> None:
    ran = _run(tmp_path, {0: _enter("600")}, directory=kept)
    assert (ran.entries, ran.stop) == (1, "")
    assert Decimal(ran.saved["peak_equity"]) == 1_000_000


def test_a_deployment_that_ran_before_and_finds_nothing_takes_no_risk(tmp_path, kept) -> None:
    ran = _run(
        tmp_path, {0: _enter("600")}, directory=kept, prepare=lambda s: s.declare_earlier_run()
    )
    assert ran.entries == 0
    assert "ran before" in ran.stop


def test_a_first_start_that_finds_a_position_takes_no_risk(tmp_path, kept, monkeypatch) -> None:
    from custos_toolkit_nautilus.adapter.coordinators.risk_state_keeper import RiskStateKeeper

    monkeypatch.setattr(RiskStateKeeper, "_position_open", lambda _self: True)
    ran = _run(tmp_path, {0: _enter("600")}, directory=kept)
    assert ran.entries == 0
    assert ran.stop == "risk state unknown: a position is open and no state was kept"


def test_without_a_directory_a_live_run_enters_and_says_it_keeps_nothing(tmp_path) -> None:
    ran = _run(tmp_path, {0: _enter("600")}, prepare=lambda s: s.declare_run_environment("testnet"))
    assert ran.entries == 1
    assert ran.strategy.risk_state_kept is False


def test_a_run_that_must_keep_its_state_takes_no_risk_without_a_directory(tmp_path) -> None:
    script = {0: _enter("600"), 1: _refused("not_written"), 2: _enter("600")}
    ran = _run(tmp_path, script, prepare=lambda s: s.require_kept_risk_state())
    assert (ran.entries, ran.strategy.refusal) == (0, "not_written")
    assert ran.stop == "risk state cannot be kept: no directory was declared"


def test_a_run_that_must_keep_its_state_and_can_enters(tmp_path, kept) -> None:
    ran = _run(
        tmp_path,
        {0: _enter("600")},
        directory=kept,
        prepare=lambda s: s.require_kept_risk_state(),
    )
    assert (ran.entries, ran.stop) == (1, "")


def test_a_state_that_cannot_be_written_keeps_entries_out_until_it_can(tmp_path, kept) -> None:
    refusing = [True]

    def prepare(s) -> None:
        keeper = s._risk_control_coordinator.keeper
        write = keeper.writer

        def writer(directory, data) -> None:
            if refusing[0]:
                raise OSError(28, "No space left on device")
            write(directory, data)

        keeper.writer = writer

    def allow(*_) -> None:
        refusing[0] = False

    script = {0: _enter("600"), 1: _enter("600"), 2: allow, 4: _enter("600")}
    ran = _run(tmp_path, script, directory=kept, prepare=prepare)
    assert (ran.entries, ran.stop) == (1, "")
    assert (kept / RISK_STATE_NAME).exists()


# ---- the reset ------------------------------------------------------------------------


def _reset(s, *_):
    s.done = s.reset_drawdown_peak(operator="wu", reason="looked at the fall")


def _refused(code: str):
    def act(s, *_):
        with pytest.raises(PeakResetRefused) as refusal:
            s.reset_drawdown_peak(operator="wu", reason="looked at the fall")
        s.refusal = refusal.value.code
        assert s.refusal == code

    return act


def test_a_reset_lets_entries_in_again_and_says_who_did_it(tmp_path, kept) -> None:
    _run(tmp_path, _TWO_ENTRIES, bars=[(1, _FALL)], directory=kept)

    def confirm(s, *_):
        s.shown = s.preview_drawdown_reset()

    script = {0: _enter("600"), 1: confirm, 2: _reset, 3: _enter("600")}
    ran = _run(tmp_path, script, directory=kept)
    assert (ran.entries, ran.stop) == (1, "")
    assert ran.strategy.shown == ran.strategy.done
    assert ran.strategy.done.waits_for_next_day is False
    (entry,) = decode_risk_state((kept / RISK_STATE_NAME).read_bytes()).resets
    assert (entry.operator, entry.reason) == ("wu", "looked at the fall")
    assert (entry.stopped_for, entry.at) == ("max_drawdown", "1970-01-01T04:00:00+00:00")
    # A restart finds it lifted, and what was decided before is still told.
    again = _run(tmp_path, {0: _enter("600")}, directory=kept)
    assert again.entries == 1
    assert decode_risk_state((kept / RISK_STATE_NAME).read_bytes()).resets == (entry,)


def test_a_reset_counts_the_whole_limit_from_what_the_account_is_worth_then(tmp_path) -> None:
    """The peak was a million; the reset at a loss of six takes 999,994 for it, and another
    fall of as much stops the account again."""
    bars = [(1, _FALL), (2, ("99", "99", "98.1", "98.1"))]
    script = {0: _enter("600"), 1: _reset}
    ran = _run(tmp_path, script, bars=bars, count=3)
    done, stop = ran.strategy.done, ran.strategy.drawdown_stop
    assert done.peak_before - done.equity > 5
    assert done.drawdown > Decimal(_LIMIT)
    assert stop is not None and stop.peak_equity == done.equity


def test_a_reset_leaves_the_days_loss_where_it_is(tmp_path) -> None:
    limits = (
        f"    max_daily_loss:\n      value: 0.000005\n    max_drawdown:\n      value: {_LIMIT}\n"
    )
    script = {**_LOSE, 3: _reset, 4: _enter("600")}
    ran = _run(tmp_path, script, bars=[(1, _FALL)], limits=limits)
    assert (ran.entries, ran.stop) == (1, "")
    assert ran.strategy.risk_controller.session_pnl < -5


def test_after_a_lost_state_a_reset_waits_for_the_next_day(tmp_path, kept) -> None:
    """How much of today's limit was spent is lost with the state."""
    _run(tmp_path, {}, directory=kept)
    _cut(kept / RISK_STATE_NAME)
    entered: list[int] = []

    def try_to_enter(s, ctx, bar):
        entered.append(bar.ts_event // _HOUR_NS)
        return _enter("600")(s, ctx, bar)

    script = {0: _reset, 1: try_to_enter, 20: try_to_enter, 23: try_to_enter}
    ran = _run(tmp_path, script, directory=kept, count=26)
    assert ran.strategy.done.waits_for_next_day is True
    assert entered == [3, 22, 25]
    assert (ran.entries, ran.stop) == (1, "")
    assert Decimal(ran.saved["paused_until"]) == 24 * _HOUR_NS


def test_a_reset_that_cannot_be_written_changes_nothing(tmp_path, kept) -> None:
    _run(tmp_path, _TWO_ENTRIES, bars=[(1, _FALL)], directory=kept)
    before = (kept / RISK_STATE_NAME).read_bytes()

    def prepare(s) -> None:
        def writer(*_) -> None:
            raise OSError(28, "No space left on device")

        s._risk_control_coordinator.keeper.writer = writer

    script = {0: _refused("not_written"), 1: _enter("600")}
    ran = _run(tmp_path, script, directory=kept, prepare=prepare)
    assert ran.strategy.refusal == "not_written"
    assert (ran.entries, ran.stop) == (0, "max_drawdown")
    assert (kept / RISK_STATE_NAME).read_bytes() == before


def test_a_reset_is_refused_where_nothing_was_stopped(tmp_path) -> None:
    assert _run(tmp_path, {0: _refused("not_stopped")}).strategy.refusal == "not_stopped"


def test_a_reset_is_refused_while_the_accounts_worth_is_not_known(tmp_path) -> None:
    def unpriced(s, *_):
        s._equity_provider._risk_equity_reliable = False
        s._equity_provider.get_risk_equity = lambda: Decimal(1)
        _refused("equity_unreliable")(s)

    script = {0: _enter("600"), 1: unpriced}
    assert _run(tmp_path, script, bars=[(1, _FALL)]).stop == "max_drawdown"


@pytest.mark.parametrize("note", ["", "  ", "x" * 501])
def test_a_reset_needs_a_name_and_a_reason(tmp_path, note) -> None:
    def act(s, *_):
        for notes in ({"operator": note, "reason": "r"}, {"operator": "wu", "reason": note}):
            with pytest.raises(PeakResetRefused) as refusal:
                s.reset_drawdown_peak(**notes)
            assert refusal.value.code == "note_missing"
        s.asked = True

    assert _run(tmp_path, {0: _enter("600"), 1: act}, bars=[(1, _FALL)]).strategy.asked
