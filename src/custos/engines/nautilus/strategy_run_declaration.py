"""What the host tells a strategy about its run before the node starts it.

A toolkit strategy that prices its own protective stops cannot see which run
environment it is in, where it may keep the checkpoint of those stops, or whether
the start-up reconciliation saw the venue's real state. Whoever runs it says so,
and until it has it takes the strictest reading. The host is that party here.

Everything is asked of the strategy by name, never by class: the strategy comes
from a signed artifact and nothing constrains its ancestry. One without
``declare_run_environment`` is not built on a toolkit that knows any of this; it is
left alone, and gets none of the guarantees.

A toolkit build that has ``declare_run_environment`` and no
``declare_checkpoint_directory`` is an unreleased one in between: it prices stops
and keeps no checkpoint, so a restart could not tell the stops it finds. On testnet
and live it is refused before anything is built.

The checkpoint directory is one per deployment instance,
``<state root>/state/protective-checkpoints/<deployment instance id>/``, for testnet
and live only: the sandbox keeps no position across a restart. It is separate from
the runner's state database. The toolkit writes its file from inside the strategy's
own event callbacks, under its own lock, and it runs also where there is no runner
state database; that database admits only its registered tables, and its writer may
be in a transaction on the same thread when a strategy event arrives.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any
from uuid import UUID

from custos.core.engine_protocol import EngineDependencyUnavailable, EngineDeploymentRefused
from custos.core.log import get_logger
from custos.engines.nautilus.strategy_hooks import install_hook

__all__ = [
    "PROTECTIVE_CHECKPOINTS",
    "confirm_reconciliation_at_start",
    "declare_run",
    "prepare_checkpoint_directory",
]

_log = get_logger("custos.nautilus_host.run_declaration")

# Where the per-instance checkpoint directories are, under the runner's state root.
PROTECTIVE_CHECKPOINTS = Path("state") / "protective-checkpoints"
# The modes whose venue keeps positions and orders while the runner is down.
_KEPT_ACROSS_RESTARTS = frozenset({"testnet", "live"})


def declare_run(
    strategy: Any,
    *,
    instance_id: str,
    trading_mode: str,
    state_root: Path | None,
    signed: bool = False,
    kept_risk_state_before: bool = False,
) -> None:
    """Declare the run environment and, on testnet and live with a state root, the
    instance's checkpoint directory. Raises ``EngineDeploymentRefused`` for a toolkit
    build without checkpoints on testnet or live and for a directory that does not meet
    the checks, and ``EngineDependencyUnavailable``, which is tried again, for one that
    could not be looked at or made."""
    declare_environment = getattr(strategy, "declare_run_environment", None)
    if not callable(declare_environment):
        return
    kept = trading_mode in _KEPT_ACROSS_RESTARTS
    declare_directory = getattr(strategy, "declare_checkpoint_directory", None)
    if kept and not callable(declare_directory):
        raise EngineDeploymentRefused(
            "strategy_toolkit_without_checkpoints",
            f"{type(strategy).__name__} was built with an unreleased toolkit that prices "
            "protective stops and keeps no checkpoint of them; rebuild the strategy with a "
            f"released toolkit to run it on {trading_mode}",
        )
    _declared(declare_environment, trading_mode)
    if not kept:
        return
    # A toolkit that keeps the strategy's risk state (the peak, the day's loss, a stop after
    # the maximum drawdown). A signed deployment may not trade on without it, and one that
    # kept it before has lost it if it finds none. An earlier toolkit has neither method.
    for wanted, name in (
        (signed, "require_kept_risk_state"),
        (kept_risk_state_before, "declare_earlier_run"),
    ):
        tell = getattr(strategy, name, None)
        if wanted and callable(tell):
            tell()
    if state_root is None:
        # Said whatever the strategy's stop mode is: the host does not read it.
        _log.warning(
            "protective_checkpoint_directory_not_declared",
            deployment_instance_id=instance_id,
            trading_mode=trading_mode,
            reason="no_state_root",
        )
        return
    directory = prepare_checkpoint_directory(state_root, instance_id)
    _judged(declare_directory, directory)
    _log.info(
        "protective_checkpoint_directory_declared",
        deployment_instance_id=instance_id,
        trading_mode=trading_mode,
    )


def prepare_checkpoint_directory(state_root: Path, instance_id: str) -> Path:
    """The instance's checkpoint directory, made if it is missing.

    Every level is checked by the toolkit's own rules (a real directory, owned by this
    user or root, writable by nobody else, under parents that are the same) and made with
    mode 0700 if it is not there. One that is there and does not meet them is refused, not
    put right. The state root itself is not made: a missing one may be a volume that is not
    mounted yet, which a directory made in its place would hide."""
    try:
        canonical = str(UUID(instance_id)) == instance_id
    except ValueError:
        canonical = False
    if not canonical:
        raise EngineDeploymentRefused(
            "protective_checkpoint_instance_invalid",
            "a checkpoint directory is named by the deployment instance's canonical UUID",
        )
    # Lazy, like every use of the toolkit here: this module is importable without it.
    from custos_toolkit_nautilus.adapter.protective_checkpoint import check_directory

    _judged(check_directory, state_root)
    directory = state_root
    for part in (*PROTECTIVE_CHECKPOINTS.parts, instance_id):
        parent, directory = directory, directory / part
        try:
            _make_private(parent, directory)
        except OSError as error:
            raise EngineDependencyUnavailable(
                f"the checkpoint directory {directory} cannot be made ({error.strerror})"
            ) from None
        _judged(check_directory, directory)
    return directory


def _make_private(parent: Path, directory: Path) -> None:
    with suppress(FileExistsError):
        os.mkdir(directory, mode=0o700)
    # So that a crash right after the first checkpoint does not take the directory with it.
    # Also for one that is there: an earlier attempt may have made it and got no further, and
    # syncing what is below it does not save its own entry in the parent.
    descriptor = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _judged(look: Callable[[Path], object], directory: Path) -> None:
    """Have ``look`` judge ``directory`` by the toolkit's rules. One found unfit stays so
    until somebody changes it: the deployment is refused for good. One that could not be
    looked at (an error of the disk, access denied, not there) is not known to be unfit, and
    the deployment is tried again."""
    from custos_toolkit_nautilus.adapter.protective_checkpoint import (
        CheckpointDirectoryError,
        CheckpointDirectoryUnreadable,
    )

    try:
        look(directory)
    except CheckpointDirectoryUnreadable as error:
        raise EngineDependencyUnavailable(str(error)) from None
    except CheckpointDirectoryError as error:
        raise EngineDeploymentRefused(
            "protective_checkpoint_directory_unsafe", str(error)
        ) from None


def _declared(declare_environment: Callable[[str], object], trading_mode: str) -> None:
    """Declare the run environment. A strategy that refuses to run there because what its
    stop mode needs of the venue was never measured for it refuses for good, before any
    node is built: nothing has reached the venue, and what rests there stays as it is."""
    from custos_toolkit_nautilus.adapter.protective_replacement import (
        VenueCapabilityNotRegistered,
    )

    try:
        declare_environment(trading_mode)
    except VenueCapabilityNotRegistered as error:
        raise EngineDeploymentRefused(
            "strategy_venue_capability_not_registered", str(error)
        ) from None


def confirm_reconciliation_at_start(
    strategy: Any, *, instance_id: str, connector: str, reconciliation: bool
) -> None:
    """Have the strategy told, as its start begins, that the venue's state was seen.

    NautilusTrader 2.0 starts the trader, and with it calls ``on_start``, only once its
    start-up reconciliation returned without an error; a failed one ends the run before any
    strategy starts. So ``on_start`` being called is what shows that it was over, and
    nothing earlier does. It shows that the venue was really read only where the adapter
    fails on a failed query, which the toolkit's table of venues says, and only with
    reconciliation on: elsewhere nothing is declared."""
    if not reconciliation or not callable(
        getattr(strategy, "declare_reconciliation_confirmed", None)
    ):
        return
    from custos_toolkit_nautilus.adapter.protective_checkpoint import (
        RECONCILIATION_CONFIRMING_VENUES,
    )

    if connector not in RECONCILIATION_CONFIRMING_VENUES:
        _log.info(
            "start_up_reconciliation_not_confirmed",
            deployment_instance_id=instance_id,
            connector=connector,
        )
        return

    def wrap(start: Callable[[], None]) -> Callable[[], None]:
        def confirmed_start() -> None:
            try:
                strategy.declare_reconciliation_confirmed(connector)
            except Exception as error:  # noqa: BLE001 - unconfirmed is the strict reading
                _log.error(
                    "start_up_reconciliation_confirmation_refused",
                    deployment_instance_id=instance_id,
                    error_type=type(error).__name__,
                )
            start()

        return confirmed_start

    install_hook(strategy, "on_start", wrap)
