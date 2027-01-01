"""Keep the strategy inside the fixture set out of everything this program shows.

The run's log and its result file are public, the fixture set may not be. Two rules hold
this. What a Runner that may have loaded the strategy logged is never quoted, only
summarised by the names in its structured lines. And whatever is printed or written into
the result is compared with the strategy's files first, so an unforeseen error message
cannot carry them out either.
"""

from __future__ import annotations

import io
import json
import re
import zipfile
from collections.abc import Iterable, Iterator, Mapping
from typing import Any, TextIO

from acceptance.runtime import wire
from acceptance.runtime.fixtures import FixtureSet

WITHHELD = "[withheld]"
_NAMED = ("event", "status", "reason_code", "level")
_NAME = re.compile(r"[A-Za-z0-9_:.-]{1,200}")
_LAST = 8
# A run of this many characters that also stands in the strategy's files is masked.
_WINDOW, _BLOCK = 16, 8


def brief(events: Iterable[Mapping[str, Any]]) -> str:
    """The names in some structured log lines, without any text they carry."""
    rows = []
    for event in events:
        names = {key: str(event[key]) for key in _NAMED if key in event}
        rows.append(
            " ".join(f"{k}={v if _NAME.fullmatch(v) else WITHHELD}" for k, v in names.items())
        )
    return "; ".join(row for row in rows if row) or "nothing"


def summary(log: str) -> str:
    """What a Runner logged last, by name."""
    events, other = [], 0
    for line in log.splitlines():
        try:
            event = json.loads(line[line.index("{") :])
        except ValueError:
            event = None
        if isinstance(event, dict) and "event" in event:
            events.append(event)
        else:
            other += 1
    return f"{brief(events[-_LAST:])} ({other} other lines withheld)"


def _texts(name: str, content: bytes) -> Iterator[str]:
    if zipfile.is_zipfile(io.BytesIO(content)):
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            for member in archive.namelist():
                yield from _texts(member, archive.read(member))
    else:
        yield content.decode("utf-8", "replace")


class Curtain:
    """Masks what a text shares with the strategy's files and settings."""

    def __init__(self, fixtures: FixtureSet) -> None:
        texts = [text for name, raw in fixtures.artifacts.items() for text in _texts(name, raw)]
        if fixtures.release is not None:
            for name, raw in fixtures.release.files.items():
                texts.extend(_texts(name, raw))
        for case in fixtures.cases.values():
            settings = _settings(case.envelope)
            for separators in ((",", ":"), (", ", ": ")):
                texts += [json.dumps(item, separators=separators) for item in settings]
        self._corpus = "\n".join(texts)
        self._blocks = {
            self._corpus[at : at + _BLOCK] for at in range(0, len(self._corpus), _BLOCK)
        }
        # A traceback repeats a source line alone, also one that is shorter than a run.
        self._lines = {line.strip() for line in self._corpus.splitlines()} - {""}

    def mask(self, text: str) -> str:
        # Several source lines quoted inside one line are separated by an escaped newline.
        return "".join(self._line(line) for line in re.split(r"(\n|\\n)", text))

    def _line(self, line: str) -> str:
        body = line.strip()
        if body in self._lines and len(body) > 2:
            return line.replace(body, WITHHELD)
        shared = [False] * len(line)
        for at in range(len(line) - _BLOCK + 1):
            if line[at : at + _BLOCK] not in self._blocks:
                continue
            for start in range(max(0, at - _WINDOW + _BLOCK), at + 1):
                window = line[start : start + _WINDOW]
                if len(window) == _WINDOW and window in self._corpus:
                    shared[start : start + _WINDOW] = [True] * _WINDOW
        out: list[str] = []
        for at, char in enumerate(line):
            if not shared[at]:
                out.append(char)
            elif at == 0 or not shared[at - 1]:
                out.append(WITHHELD)
        return "".join(out)


def _settings(envelope: bytes) -> list[Any]:
    """The strategy's settings in a signed command; a policy has none."""
    try:
        spec = wire.event_of(envelope)[1]["payload"]["deployment_spec"]
    except (KeyError, TypeError, ValueError):
        return []
    return [value for name, value in spec.items() if name.endswith("_config") and value]


class Screen(io.TextIOBase):
    """A text stream that masks every complete line before it passes it on."""

    def __init__(self, stream: TextIO, curtain: Curtain) -> None:
        self._stream, self._curtain, self._held = stream, curtain, ""

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        *lines, self._held = (self._held + text).split("\n")
        for line in lines:
            self._stream.write(self._curtain.mask(line) + "\n")
        return len(text)

    def finish(self) -> None:
        if self._held:
            self._stream.write(self._curtain.mask(self._held))
            self._held = ""
        self._stream.flush()

    def flush(self) -> None:
        self._stream.flush()
