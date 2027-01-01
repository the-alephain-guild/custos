"""Resolve an immutable registration from a full publisher checkout."""

from __future__ import annotations

import hashlib
import re
import subprocess
from pathlib import Path


def registration_commit(root: Path, receipt: str, requested: str | None = None) -> str:
    """Resolve both files together; a shallow boundary looks like their introduction."""
    if not re.fullmatch(
        r"docs/authority/receipts/custos-toolkit-rc[1-9][0-9]*-authority-v1\.json", receipt
    ):
        raise ValueError("invalid toolkit receipt path")
    root = root.resolve()

    def git(*args: str) -> bytes:
        result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=False)
        if result.returncode:
            raise ValueError("cannot read toolkit registration history")
        return result.stdout

    if (
        git("rev-parse", "--is-shallow-repository").strip() != b"false"
        or Path(git("rev-parse", "--show-toplevel").decode().strip()).resolve() != root
    ):
        raise ValueError("full Custos history required for toolkit registration (fetch-depth: 0)")
    head = git("rev-parse", "HEAD").decode().strip()
    sidecar = receipt + ".sha256"
    changes = git("log", "-2", "--format=%H", head, "--", receipt, sidecar).decode().splitlines()
    if len(changes) != 1 or not re.fullmatch("[0-9a-f]{40}", changes[0]):
        raise ValueError("expected a single immutable toolkit registration in history")
    revision = changes[0]
    if requested is not None and requested != revision:
        raise ValueError("toolkit authority commit differs from the registration")

    def original(name: str) -> bytes:
        path = root / name
        if path.resolve() != path or not path.is_file():
            raise ValueError("expected a regular toolkit registration file")
        content = git("cat-file", "blob", f"{revision}:{name}")
        if path.read_bytes() != content or git("cat-file", "blob", f"{head}:{name}") != content:
            raise ValueError("toolkit receipt differs from the registration commit")
        return content

    digest = hashlib.sha256(original(receipt)).hexdigest()
    if original(sidecar) != f"{digest}  {Path(receipt).name}\n".encode():
        raise ValueError("toolkit registration checksum differs")
    return revision
