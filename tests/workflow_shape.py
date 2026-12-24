"""Read a workflow file as steps and commands, for tests about its shape."""

from __future__ import annotations

import re
import shlex
import subprocess
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]


class Workflow:
    def __init__(self, name: str) -> None:
        self.path = ROOT / ".github/workflows" / name
        self.text = self.path.read_text(encoding="utf-8")
        # YAML 1.1 reads the key "on" as a boolean.
        self.value: dict[Any, Any] = yaml.safe_load(self.text)
        self.triggers = self.value[True]
        ((self.job_name, self.job),) = self.value["jobs"].items()
        self.steps: list[dict[str, Any]] = self.job["steps"]

    def at(self, text: str) -> int:
        """The position of the only step whose commands contain this text."""
        (found,) = [i for i, step in enumerate(self.steps) if text in step.get("run", "")]
        return found

    def commands(self, *start: str) -> list[list[str]]:
        """Every command that starts with these words, split as a shell would."""
        joined = "\n".join(step.get("run", "") for step in self.steps).replace("\\\n", " ")
        lines = [shlex.split(line, comments=True) for line in joined.splitlines()]
        return [line for line in lines if line[: len(start)] == list(start)]

    def require_safe_steps(self) -> None:
        """Pinned actions, valid shell, and no expression pasted into a command."""
        for step in self.steps:
            if "uses" in step:
                assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", step["uses"]), step
            else:
                assert "${{" not in step["run"], step["name"]
                subprocess.run(["bash", "-n"], input=step["run"], text=True, check=True)
                assert "set -euo pipefail" in step["run"] or len(self._logical(step)) == 1, step

    @staticmethod
    def _logical(step: dict[str, Any]) -> list[str]:
        return step["run"].replace("\\\n", " ").strip().splitlines()


def option(command: list[str], name: str) -> str:
    assert command.count(name) == 1, (name, command)
    return command[command.index(name) + 1]
