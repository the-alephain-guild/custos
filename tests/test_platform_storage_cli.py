"""Real SQLite files in a temporary host. No production configuration is opened."""

import os
import shutil
from pathlib import Path

import pytest

from custos.cli.subcommands import main, platform_storage
from custos.core.platform_process_fence import PlatformProcessRegistry
from custos.core.runner_fact import RunnerFactOutbox
from custos.core.runner_toml import RunnerToml
from tests.test_runner_toml import _sample_record


@pytest.fixture
def installation(tmp_path, monkeypatch, capsys):
    root = tmp_path.resolve()
    registry = root / "platform"
    state = root / "runner"
    config = root / "platform-authority.toml"
    monkeypatch.setattr(platform_storage, "REGISTRY", registry)
    monkeypatch.setattr(platform_storage, "STATE", state)
    monkeypatch.setattr(
        PlatformProcessRegistry,
        "open_machine_authority",
        staticmethod(
            lambda *, read_only=False: PlatformProcessRegistry._open_machine_authority(
                config, os.geteuid(), read_only=read_only
            )
        ),
    )
    assert main(["platform-storage", "initialize"]) == 0
    config.write_text(capsys.readouterr().out)
    config.chmod(0o444)
    RunnerToml.write(state / "runner.toml", _sample_record())
    return state, registry, config


def run(action):
    return main(["platform-storage", action])


def create_transport_store(state: Path):
    return RunnerFactOutbox(state / "state" / "runner-fact-outbox.db")


def test_check_never_creates_and_registration_is_idempotent(installation, capsys):
    state, registry, _ = installation
    marker = (registry / "registry.identity").read_bytes()
    assert run("initialize") == 1
    assert run("register") == 1
    assert not (state / "state" / "runner-fact-outbox.db").exists()
    outbox = create_transport_store(state)
    original = outbox.platform_storage_snapshot()
    assert run("check") == 1
    assert run("register") == 0
    assert run("check") == 0
    assert capsys.readouterr().out.strip() == '{"registered":true}'
    assert run("register") == 0
    assert (registry / "registry.identity").read_bytes() == marker
    platform_storage.bind_existing_store(state, require_retired=True)
    assert original == outbox.platform_storage_snapshot()
    assert (state / "state" / "account-verification").stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize(
    "damage", ["missing", "replaced", "substituted", "journal", "configuration", "untrusted"]
)
def test_registration_cannot_adopt_a_replacement_or_repair_missing_storage(installation, damage):
    state, registry, config = installation
    outbox = create_transport_store(state)
    assert run("register") == 0
    path = outbox.path
    old = path.with_suffix(".prior")
    journal = state / "state" / "account-verification"
    if damage in ("missing", "replaced", "substituted"):
        path.rename(old)
        if damage == "replaced":
            shutil.copy2(old, path)
        if damage == "substituted":
            path.symlink_to(old)
    elif damage == "journal":
        journal.rename(state / "retained")
    elif damage == "configuration":
        config.rename(config.with_suffix(".prior"))
    else:
        config.chmod(0o666)
    assert run("check") == 1
    assert run("register") == 1
    if damage == "journal":
        assert not journal.exists()
    if damage == "missing":
        assert not path.exists()


def test_publications_require_a_clean_read_only_mount(installation, monkeypatch, capsys):
    import fcntl
    import json
    from types import SimpleNamespace

    from custos.core import offline_sqlite

    state, registry, _ = installation
    original = create_transport_store(state)
    assert run("register") == 0
    assert run("publications") == 1
    real = os.statvfs

    def readonly(path):
        return SimpleNamespace(f_flag=real(path).f_flag | os.ST_RDONLY)

    monkeypatch.setattr(offline_sqlite.os, "statvfs", readonly)
    assert run("publications") == 0
    assert json.loads(capsys.readouterr().out)["blocks"] == []
    for path in (original.path, registry / "registry.sqlite3"):
        assert offline_sqlite.store_uri(path, read_only=True).endswith("?mode=ro")
        # A clean writer close checkpoints the temporary test file and
        # removes the empty WAL left by the earlier read-only registration.
        import sqlite3

        db = sqlite3.connect(path)
        db.execute("SELECT count(*) FROM sqlite_master").fetchone()
        db.close()
        for suffix in ("-wal", "-journal", "-shm"):
            sidecar = path.with_name(path.name + suffix)
            assert not sidecar.exists()
            sidecar.write_bytes(b"unresolved")
            assert run("publications") == 1
            assert sidecar.read_bytes() == b"unresolved"
            sidecar.unlink()
    fd = os.open(state / "state", os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert run("publications") == 1
    finally:
        os.close(fd)
    with pytest.raises(ValueError, match="changed"):
        with offline_sqlite.stopped_databases(original.path, registry / "registry.sqlite3"):
            assert offline_sqlite.store_uri(original.path, read_only=True).endswith("immutable=1")
            assert offline_sqlite.store_uri(original.path, read_only=False).endswith("mode=rw")
            assert "immutable" not in offline_sqlite.store_uri(state / "other", read_only=True)
            (state / "state" / "unexpected").touch()
    assert "immutable" not in offline_sqlite.store_uri(original.path, read_only=True)
    assert not capsys.readouterr().out
