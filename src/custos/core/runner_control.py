"""The running daemon's local control entry.

A command that changes what a running deployment may do has to act inside the daemon:
another process writing the state store would leave the daemon's own view unchanged. The
command line therefore only carries the request and shows the answer. It opens no vault
and signs nothing.

The entry is a Linux abstract Unix socket. It has no path, so no mount exposes it and it
is reachable only from the daemon's own network namespace, which ``docker exec`` joins.
Both sides check that the other runs as the same user. That keeps out another user, not
other code running as the runner itself.

One connection carries one JSON line each way.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import struct
import sys
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any

from custos.core.log import get_logger

_log = get_logger("custos.runner-control")

CONTROL_REVISION = 1
MAX_MESSAGE_BYTES = 16 * 1024
READ_TIMEOUT_SECS = 5.0
ANSWER_TIMEOUT_SECS = 60.0
_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_PEER = struct.Struct("3i")

ControlHandler = Callable[[Mapping[str, Any]], Awaitable[Mapping[str, Any]]]


class ControlUnavailable(RuntimeError):
    """No request was sent, so nothing changed."""


class ControlOutcomeUnknown(RuntimeError):
    """The request was sent and no usable answer came back; it may have taken effect."""


class ControlRefused(RuntimeError):
    """The daemon turned the request down and changed nothing."""

    def __init__(self, code: str, message: str) -> None:
        if _CODE.fullmatch(code) is None:
            raise ValueError("control refusal needs a closed code")
        super().__init__(message)
        self.code = code


def control_address(state_store: Path) -> str:
    """The entry of the daemon that holds this state store."""

    if sys.platform != "linux":
        raise ControlUnavailable("the runner's local control entry requires Linux abstract sockets")
    digest = sha256(os.fsencode(state_store.resolve())).hexdigest()
    return f"\0custos-runner-control-v{CONTROL_REVISION}-{digest[:32]}"


def _peer(connection: socket.socket) -> tuple[int, int]:
    """The process and user at the other end, as the kernel recorded them."""

    pid, uid, _gid = _PEER.unpack(
        connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _PEER.size)
    )
    return pid, uid


def _encode(message: Mapping[str, Any]) -> bytes:
    data = json.dumps(message, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode()
    if len(data) >= MAX_MESSAGE_BYTES:
        raise ValueError("control message is too long")
    return data + b"\n"


def _decode(line: bytes) -> dict[str, Any]:
    if not line.endswith(b"\n"):
        raise ValueError("control message was cut short")
    message = json.loads(line)
    if type(message) is not dict:
        raise ValueError("control message must be an object")
    return message


@dataclass(frozen=True, slots=True)
class _Request:
    command: str
    arguments: dict[str, Any]


def _request(line: bytes) -> _Request:
    message = _decode(line)
    if (
        set(message) != {"revision", "command", "arguments"}
        or type(message["revision"]) is not int
        or type(message["command"]) is not str
        or type(message["arguments"]) is not dict
    ):
        raise ValueError("control request has unexpected fields")
    if message["revision"] != CONTROL_REVISION:
        raise ControlRefused("control_revision_unsupported", "the runner speaks another revision")
    return _Request(message["command"], message["arguments"])


class RunnerControlServer:
    """Answers local commands inside the daemon's event loop."""

    def __init__(self, address: str, handlers: Mapping[str, ControlHandler]) -> None:
        self._address = address
        self._handlers = dict(handlers)
        self._server: asyncio.Server | None = None
        self._active: set[asyncio.Task[None]] = set()

    async def start(self) -> None:
        self._server = await asyncio.start_unix_server(
            self._serve, path=self._address, limit=MAX_MESSAGE_BYTES
        )

    async def close(self) -> None:
        """Stop listening, then let the commands already accepted finish."""

        if self._server is None:
            return
        self._server.close()
        while self._active:
            await asyncio.wait(self._active)
        await self._server.wait_closed()
        self._server = None

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        self._active.add(task)
        try:
            await self._answer(reader, writer)
        except OSError:
            # The caller went away; whatever the command did stands.
            _log.warning("runner_control_caller_lost")
        except Exception:
            # Whether anything changed is not known here, so no answer claims either.
            _log.exception("runner_control_command_failed")
        finally:
            self._active.discard(task)
            writer.close()

    async def _answer(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        pid, uid = _peer(writer.get_extra_info("socket"))
        if uid != os.geteuid():
            _log.error("runner_control_peer_refused", peer_pid=pid, peer_uid=uid)
            return
        try:
            try:
                request = _request(await asyncio.wait_for(reader.readline(), READ_TIMEOUT_SECS))
            except (TimeoutError, ValueError) as exc:
                raise ControlRefused("control_request_invalid", "not a control request") from exc
            data = _encode({"ok": True, "result": dict(await self._run(request, pid))})
        except ControlRefused as exc:
            data = _encode({"ok": False, "code": exc.code, "message": str(exc)})
        writer.write(data)
        async with asyncio.timeout(READ_TIMEOUT_SECS):
            await writer.drain()

    async def _run(self, request: _Request, pid: int) -> Mapping[str, Any]:
        handler = self._handlers.get(request.command)
        if handler is None:
            raise ControlRefused("control_command_unknown", "the runner has no such command")
        _log.info("runner_control_command", command=request.command, peer_pid=pid)
        return await handler(request.arguments)


def send_command(
    address: str,
    command: str,
    arguments: Mapping[str, Any],
    *,
    timeout: float = ANSWER_TIMEOUT_SECS,
) -> dict[str, Any]:
    """Ask the running daemon to do one thing and return what it reports."""

    data = _encode({"revision": CONTROL_REVISION, "command": command, "arguments": dict(arguments)})
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(timeout)
        try:
            connection.connect(address)
        except OSError as exc:
            raise ControlUnavailable("no running runner answers for this state store") from exc
        # The name is free for any process in this namespace to take while the runner is down.
        if _peer(connection)[1] != os.geteuid():
            raise ControlUnavailable("the control entry belongs to another user")
        try:
            connection.sendall(data)
            with connection.makefile("rb") as stream:
                answer = _decode(stream.readline(MAX_MESSAGE_BYTES + 1))
        except (OSError, ValueError) as exc:
            raise ControlOutcomeUnknown("the runner gave no usable answer") from exc
    if answer.get("ok") is True and type(answer.get("result")) is dict:
        return answer["result"]
    code, message = answer.get("code"), answer.get("message")
    if answer.get("ok") is False and type(code) is str and type(message) is str:
        raise ControlRefused(code, message)
    raise ControlOutcomeUnknown("the runner gave no usable answer")


__all__ = [
    "ControlHandler",
    "ControlOutcomeUnknown",
    "ControlRefused",
    "ControlUnavailable",
    "RunnerControlServer",
    "control_address",
    "send_command",
]
