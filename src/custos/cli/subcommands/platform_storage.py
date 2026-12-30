"""Offline installation steps for a dedicated, managed execution host."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import stat
import sys
from pathlib import Path
from uuid import UUID, uuid4

from custos.core.platform_process_fence import PlatformProcessRegistry
from custos.core.platform_process_identity import PlatformFenceError
from custos.core.runner_fact import RunnerFactOutbox, RunnerStateStore
from custos.core.runner_toml import RunnerToml, require_attested

REGISTRY = Path("/var/lib/custos/platform")
STATE = Path("/home/custos/.arx")


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "platform-storage", help="Install or check the local process registry offline."
    )
    parser.add_argument("action", choices=("initialize", "register", "check", "publications"))
    parser.set_defaults(handler=run)


def _initialize() -> str:
    # Only the administrator's installer may place the resulting public binding in /etc.
    registry = PlatformProcessRegistry.initialize(REGISTRY, host_scope_id=uuid4())
    try:
        binding = registry.binding
        return (
            "schema_version = 1\n"
            f'authority_root = "{binding.authority_root}"\n'
            f'registry_id = "{binding.registry_id}"\n'
            f'host_scope_id = "{binding.host_scope_id}"\n'
        )
    finally:
        registry.close()


def _private(directory: Path) -> None:
    info = directory.lstat()
    if (
        directory.resolve(strict=True) != directory
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
    ):
        raise PlatformFenceError("platform_registry_storage_unsafe")


def bind_existing_store(
    root: Path, *, install: bool = False, require_retired: bool = False
) -> None:
    """Bind an existing transport outbox once. A daemon may only check it."""
    _private(root)
    _private(root / "state")
    metadata = require_attested(
        RunnerToml.read(root / "runner.toml"), action="bind platform storage"
    )
    outbox = RunnerFactOutbox(root / "state" / "runner-fact-outbox.db", read_only=True)
    store = RunnerStateStore(
        outbox=outbox,
        identity=None,
        tenant_id=metadata.tenant_id,
        runner_id=UUID(metadata.runner_id),
        authority_resolver=None,
    )
    registry = PlatformProcessRegistry.open_machine_authority(read_only=not install)
    if registry is None:
        raise PlatformFenceError("platform_registry_unavailable")
    try:
        if registry.binding.authority_root != REGISTRY:
            raise PlatformFenceError("platform_registry_binding_invalid")
        verification = root / "state" / "account-verification"
        if install:
            # Never re-create an already registered node's missing recovery directory.
            try:
                registry.require_registered_store(store)
            except PlatformFenceError as error:
                if error.reason_code != "platform_storage_unregistered":
                    raise
                if not os.path.lexists(verification):
                    verification.mkdir(mode=0o700)
                _private(verification)
                registry.register_store(store)
        registry.require_registered_store(store)
        if require_retired:
            registry.require_retired_store(store)
        _private(verification)
    finally:
        registry.close()


def _publications() -> dict[str, object]:
    from custos.core.offline_sqlite import stopped_databases
    from custos.core.publication_summary import summarize

    path = STATE / "state" / "runner-fact-outbox.db"
    with stopped_databases(path, REGISTRY / "registry.sqlite3"):
        bind_existing_store(STATE)
        meta = RunnerToml.read(STATE / "runner.toml")
        store = RunnerFactOutbox(path, read_only=True)
        with store.scoped_connection() as db:
            db.execute("BEGIN")
            if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError("unreadable ledger")
            blocks = summarize(db, meta.tenant_id, meta.runner_id)
    return {"tenant": meta.tenant_id, "runner": meta.runner_id, "blocks": blocks}


def run(args: argparse.Namespace) -> int:
    try:
        if args.action == "initialize":
            sys.stdout.write(_initialize())
        elif args.action == "publications":
            print(json.dumps(_publications(), separators=(",", ":")))
        else:
            bind_existing_store(STATE, install=args.action == "register")
            if args.action == "check":
                print('{"registered":true}')
        return 0
    except (OSError, TypeError, ValueError, RuntimeError, sqlite3.Error) as error:
        reason = (
            error.reason_code if isinstance(error, PlatformFenceError) else type(error).__name__
        )
        print(f"Platform storage check refused ({reason})", file=sys.stderr)
        return 1
