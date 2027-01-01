"""Docker containers, volumes and the closed network one acceptance run uses.

Everything is created under one run name and removed when the run ends. The network
is internal, so neither the candidate nor the broker can reach any other host.
"""

from __future__ import annotations

import io
import json
import subprocess
import tarfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

RUNNER_UID = 1000
COMMAND_TIMEOUT = 60


class ContainerError(RuntimeError):
    """Docker refused a step the harness needs."""


def docker(
    *arguments: str,
    stdin: bytes | None = None,
    check: bool = True,
    timeout: float = COMMAND_TIMEOUT,
) -> subprocess.CompletedProcess[bytes]:
    try:
        result = subprocess.run(
            ("docker", *arguments), input=stdin, capture_output=True, timeout=timeout, check=False
        )
    except subprocess.TimeoutExpired as error:
        raise ContainerError(f"docker {arguments[0]} exceeded {timeout:g}s") from error
    if check and result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()[-400:]
        raise ContainerError(f"docker {arguments[0]} failed: {detail}")
    return result


@dataclass(frozen=True)
class File:
    content: bytes
    mode: int = 0o600
    uid: int = RUNNER_UID


@dataclass(frozen=True)
class Entry:
    """One path as it is on a volume, read from outside the container that wrote it."""

    kind: str
    mode: int
    uid: int
    gid: int
    content: bytes


def _archive(files: Mapping[str, File]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        folders: set[str] = set()
        for path, file in files.items():
            parts = path.split("/")[:-1]
            for depth in range(1, len(parts) + 1):
                folder = "/".join(parts[:depth])
                if folder in folders:
                    continue
                folders.add(folder)
                info = tarfile.TarInfo(folder)
                info.type, info.mode = tarfile.DIRTYPE, 0o755
                info.uid = info.gid = file.uid
                archive.addfile(info)
            info = tarfile.TarInfo(path)
            info.size, info.mode, info.uid, info.gid = (
                len(file.content),
                file.mode,
                file.uid,
                file.uid,
            )
            archive.addfile(info, io.BytesIO(file.content))
    return buffer.getvalue()


class Lab:
    """The containers, volumes and network of one run."""

    def __init__(self, name: str, helper_image: str) -> None:
        self.name = name
        self.label = f"custos.acceptance.run={name}"
        self._helper_image = helper_image
        self._sequence = 0
        docker("network", "create", "--internal", "--label", self.label, name)
        network = json.loads(docker("network", "inspect", name).stdout)[0]
        self.gateway = str(network["IPAM"]["Config"][0]["Gateway"])

    def next_name(self, role: str) -> str:
        self._sequence += 1
        return f"{self.name}-{role}-{self._sequence}"

    def volume(self, role: str) -> str:
        name = self.next_name(role)
        docker("volume", "create", "--label", self.label, name)
        return name

    def _holder(self, volume: str) -> str:
        name = self.next_name("files")
        docker(
            "create", "--name", name, "--label", self.label, "--network", "none",
            "--mount", f"type=volume,src={volume},dst=/volume", self._helper_image,
        )  # fmt: skip
        return name

    def write(self, volume: str, files: Mapping[str, File]) -> None:
        holder = self._holder(volume)
        try:
            docker("cp", "-", f"{holder}:/volume", stdin=_archive(files))
        finally:
            docker("rm", "-f", holder)

    def read(self, volume: str) -> dict[str, Entry]:
        """Every path on a volume with its owner and mode, as an operator would find it."""
        holder = self._holder(volume)
        try:
            raw = docker("cp", f"{holder}:/volume", "-").stdout
        finally:
            docker("rm", "-f", holder)
        entries: dict[str, Entry] = {}
        with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
            for member in archive:
                handle = archive.extractfile(member) if member.isfile() else None
                kind = "file" if member.isfile() else "dir" if member.isdir() else "other"
                entries[member.name.removeprefix("volume").strip("/") or "."] = Entry(
                    kind,
                    member.mode & 0o7777,
                    member.uid,
                    member.gid,
                    handle.read() if handle else b"",
                )
        return entries

    def delete(self, volume: str, path: str) -> None:
        docker(
            "run", "--rm", "--label", self.label, "--network", "none", "--user", "0",
            "--mount", f"type=volume,src={volume},dst=/volume",
            "--entrypoint", "rm", self._helper_image, f"/volume/{path}",
        )  # fmt: skip

    def copy(self, volume: str, role: str) -> str:
        """A second volume with the same bytes, owners and modes, like a restored backup."""
        target = self.volume(role)
        docker(
            "run", "--rm", "--label", self.label, "--network", "none", "--user", "0",
            "--mount", f"type=volume,src={volume},dst=/from,readonly",
            "--mount", f"type=volume,src={target},dst=/to",
            "--entrypoint", "cp", self._helper_image, "-a", "/from/.", "/to/",
        )  # fmt: skip
        return target

    def close(self) -> None:
        for kind, remove in (
            ("ps", ("rm", "-f", "-v")),
            ("volume", ("volume", "rm", "-f")),
            ("network", ("network", "rm")),
        ):
            listing = ("ps", "-aq") if kind == "ps" else (kind, "ls", "-q")
            found = docker(*listing, "--filter", f"label={self.label}", check=False).stdout.split()
            if found:
                docker(*remove, *(item.decode() for item in found), check=False)


@dataclass
class Container:
    lab: Lab
    name: str

    @classmethod
    def start(
        cls,
        lab: Lab,
        role: str,
        image: str,
        command: Sequence[str],
        *,
        options: Sequence[str] = (),
    ) -> Container:
        name = lab.next_name(role)
        docker(
            "run", "-d", "--pull", "never", "--name", name, "--label", lab.label,
            "--network", lab.name, *options, image, *command,
        )  # fmt: skip
        return cls(lab, name)

    def inspect(self) -> dict[str, Any]:
        return json.loads(docker("inspect", self.name).stdout)[0]

    @property
    def address(self) -> str:
        return str(self.inspect()["NetworkSettings"]["Networks"][self.lab.name]["IPAddress"])

    @property
    def running(self) -> bool:
        return bool(self.inspect()["State"]["Running"])

    def logs(self) -> str:
        result = docker("logs", self.name, check=False)
        return (result.stdout + result.stderr).decode("utf-8", "replace")

    def execute(self, *command: str, timeout: float = COMMAND_TIMEOUT) -> tuple[int, str]:
        result = docker("exec", self.name, *command, check=False, timeout=timeout)
        return result.returncode, (result.stdout + result.stderr).decode("utf-8", "replace")

    def kill(self, signal: str = "KILL") -> None:
        docker("kill", "--signal", signal, self.name)

    def wait(self, timeout: float) -> int:
        """Exit status, or ContainerError when it is still running after `timeout`."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = self.inspect()["State"]
            if not state["Running"]:
                return int(state["ExitCode"])
            time.sleep(0.2)
        raise ContainerError(f"{self.name} did not exit within {timeout:g}s")

    def remove(self) -> None:
        docker("rm", "-f", self.name, check=False)
