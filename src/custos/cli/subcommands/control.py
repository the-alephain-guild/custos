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
        "Allow new exposure again after a takeover.",
        "takeover_id",
        "The takeover being confirmed, as `health` shows it.",
    ),
    "clear-drawdown-hold": (
        "Allow new entries again after the strategy's drawdown limit stopped them.",
        "trigger_event_id",
        "The event that recorded the stop.",
    ),
    "clear-entry-hold": (
        "Allow new entries again after a protective stop could not be placed.",
        "hold_id",
        "The hold being cleared, as `health` shows it.",
    ),
}
RESTART_REASONS = ("host_maintenance", "promotion_receipt_renewed")


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "control", help="Ask the running daemon to change what a deployment may do."
    )
    actions = parser.add_subparsers(
        dest="action",
        required=True,
        metavar="{" + ",".join((*_EVENT_COMMANDS, "plan-restart")) + "}",
    )
    for name, (summary, event, event_help) in _EVENT_COMMANDS.items():
        action = actions.add_parser(name, help=summary, description=summary)
        action.add_argument("--deployment-instance-id", required=True, type=UUID)
        action.add_argument("--generation", required=True, type=_generation)
        action.add_argument(f"--{event.replace('_', '-')}", required=True, help=event_help)
        _add_common(action, name, ("deployment_instance_id", "generation", event))

    summary = "Record a restart about to be made, so that it does not use up the restart budget."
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
        print(f"{exc}; it may have taken effect, so check `health` first", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0
