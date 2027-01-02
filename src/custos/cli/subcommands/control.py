"""``arx-runner control`` — ask the running daemon to change what a deployment may do.

Run it inside the runner's container, as the runner's own user. The daemon does the work
and keeps the record; when it is not running the command changes nothing. Each command
names the instance, the generation and the event it answers to, so a command prepared for
an earlier event cannot act on a later one.

``--operator`` is attribution, not authentication.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from uuid import UUID

from custos.cli.subcommands.breaker import DEFAULT_RUNNER_FACT_OUTBOX
from custos.core.runner_control import (
    ControlOutcomeUnknown,
    ControlRefused,
    ControlUnavailable,
    control_address,
    send_command,
)

# name: (what it does, the event it answers to, that event's help)
_EVENT_COMMANDS = {
    "release-reduce-only": (
        "Allow new exposure again after a takeover. Look first whether the position's stop is "
        "at the venue: once released, the strategy may add to the position.",
        "takeover_id",
        "The takeover being confirmed, as `control show` names it.",
    ),
    "reset-drawdown-peak": (
        "Allow new entries again after the strategy's maximum drawdown stopped them. What the "
        "account is worth now becomes its peak, so the whole drawdown may be lost once more.",
        "stopped_at",
        "The stop being ended, by its time as `control show` gives it.",
    ),
}
_ENTER = "enter-reduce-only"
RESTART_REASONS = ("host_maintenance",)


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "control", help="Ask the running daemon to change what a deployment may do."
    )
    actions = parser.add_subparsers(
        dest="action",
        required=True,
        metavar="{" + ",".join(("show", _ENTER, *_EVENT_COMMANDS, "plan-restart")) + "}",
    )
    summary = "Show the running deployments and what keeps each from adding to its position."
    show = actions.add_parser("show", help=summary, description=summary)
    show.add_argument("--runner-fact-outbox", type=Path, default=DEFAULT_RUNNER_FACT_OUTBOX)
    show.set_defaults(handler=_send, command="show", fields=())
    summary = "Stop a deployment from adding to its position. Closing and stops go on."
    enter = actions.add_parser(_ENTER, help=summary, description=summary)
    enter.add_argument("--deployment-instance-id", required=True, type=UUID)
    _add_common(enter, _ENTER, ("deployment_instance_id",))
    for name, (summary, event, event_help) in _EVENT_COMMANDS.items():
        action = actions.add_parser(name, help=summary, description=summary)
        action.add_argument("--deployment-instance-id", required=True, type=UUID)
        action.add_argument("--generation", required=True, type=_generation)
        action.add_argument(f"--{event.replace('_', '-')}", required=True, help=event_help)
        _add_common(action, name, ("deployment_instance_id", "generation", event))

    summary = (
        "Announce a restart of this runner for maintenance, so that it uses up no restart of "
        "a deployment. It stops nothing; the next start within 12 hours uses it up."
    )
    restart = actions.add_parser("plan-restart", help=summary, description=summary)
    restart.add_argument("--cause", required=True, choices=RESTART_REASONS)
    _add_common(restart, "plan-restart", ("cause",))


def _generation(value: str) -> int:
    number = int(value)
    if number < 1:
        raise ValueError("generation starts at 1")
    return number


def _add_common(parser: argparse.ArgumentParser, name: str, fields: tuple[str, ...]) -> None:
    parser.add_argument(
        "--operator", required=True, help="Who asks for it. Attribution, not authentication."
    )
    parser.add_argument("--reason", required=True, help="Why it is safe to do.")
    parser.add_argument("--runner-fact-outbox", type=Path, default=DEFAULT_RUNNER_FACT_OUTBOX)
    parser.set_defaults(
        handler=_send, command=name.replace("-", "_"), fields=(*fields, "operator", "reason")
    )


def _warn_on_incomplete_hold(command: str, result: dict[str, object]) -> None:
    if command == "enter_reduce_only" and result.get("orders_that_could_still_add") != 0:
        print(
            "Reduce-only is active. Please check open orders at the venue because cancellation is unconfirmed.",
            file=sys.stderr,
        )
    if command != "show":
        return
    deployments = result.get("deployments")
    if not isinstance(deployments, list):
        return
    for row in deployments:
        if not isinstance(row, dict):
            continue
        reasons = row.get("new_exposure_refused_by")
        if (
            isinstance(reasons, list)
            and "reduce_only" in reasons
            and row.get("reduce_only") is None
        ):
            print(
                "A local reduce-only hold has no confirmed record. Check storage and signing, "
                "then confirm the hold with control show before restarting.",
                file=sys.stderr,
            )
            return


def _send(args: argparse.Namespace) -> int:
    arguments = {}
    for field in args.fields:
        value = getattr(args, field)
        arguments[field] = value if type(value) is int else str(value)
    try:
        result = send_command(control_address(args.runner_fact_outbox), args.command, arguments)
    except ControlUnavailable as exc:
        print(f"nothing was changed: {exc}", file=sys.stderr)
        return 1
    except ControlRefused as exc:
        print(f"refused, nothing was changed: {exc} ({exc.code})", file=sys.stderr)
        return 1
    except ControlOutcomeUnknown as exc:
        print(f"{exc}; it may have taken effect, so look at `control show` first", file=sys.stderr)
        return 2
    _warn_on_incomplete_hold(args.command, result)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0
