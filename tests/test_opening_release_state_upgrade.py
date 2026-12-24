"""The pinned actual predecessor survives an atomic in-place kernel upgrade."""

from __future__ import annotations

import base64
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from uuid import UUID

import pytest

from custos.core.platform_process_fence import PlatformProcessRegistry
from custos.core.platform_process_identity import (
    OPENING_EXTENSION_MARKERS,
    PAPERTRADE_NATIVE_SEND_MARKER,
    PAPERTRADE_NATIVE_SEND_TABLE,
    PAPERTRADE_OPENING_DISPATCH_TABLE,
    RECOVERED_OPENING_FACTS_MARKER,
    RECOVERED_OPENING_FACTS_TABLE,
    REFUSAL_PENDING_STOP_TABLE,
    RUNNER_STATE_EXTENSION_STEPS,
    PlatformAuthorityBinding,
    PlatformFenceError,
)
from custos.core.runner_fact import RunnerFactOutbox
from tests.test_runner_fact_store import _runner_fact_store

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def predecessor_code(tmp_path_factory):
    root = tmp_path_factory.mktemp("opening-predecessor-source")
    archive = subprocess.run(
        ["git", "archive", "bbfa18ea41d5603641b10c7129f21ff9b28b1d50"],
        cwd=ROOT,
        check=True,
        capture_output=True,
    )
    subprocess.run(["tar", "-x", "-C", str(root)], input=archive.stdout, check=True)
    return root


@pytest.fixture
def predecessor(tmp_path, predecessor_code):
    environment = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(predecessor_code), str(predecessor_code / "src")]),
    }
    subprocess.run(
        [sys.executable, str(ROOT / "tests/fixtures/create_pre_opening_state.py"), str(tmp_path)],
        cwd=predecessor_code,
        env=environment,
        check=True,
        capture_output=True,
    )
    return tmp_path, json.loads((tmp_path / "expected.json").read_text())


def test_real_predecessor_keeps_store_stream_signed_bytes_and_registry_binding(predecessor):
    directory, before = predecessor
    database = directory / "runner.sqlite3"
    outbox = RunnerFactOutbox(database)
    after = outbox.platform_storage_snapshot()
    assert str(after.store_id) == before["store_id"]
    assert after.mutation_seq == before["mutation_seq"]
    with outbox._connect() as connection:
        assert [
            base64.b64encode(row[0]).decode()
            for row in connection.execute(
                "SELECT payload FROM runner_fact_outbox ORDER BY source_seq_start"
            )
        ] == before["outbox"]
        assert [
            list(row) for row in connection.execute("SELECT * FROM runner_fact_stream")
        ] == before["stream"]
        assert [
            list(row) for row in connection.execute("SELECT * FROM platform_process_heads")
        ] == before["bindings"]
    assert RunnerFactOutbox(database).platform_storage_snapshot() == after
    _, store = _runner_fact_store(database)
    registry = PlatformProcessRegistry.open_registered(
        PlatformAuthorityBinding(
            directory / "authority", UUID(before["registry_id"]), UUID(before["host_scope_id"])
        )
    )
    try:
        registry.register_store(store)
    finally:
        registry.close()


@pytest.mark.parametrize(
    "missing_tables",
    [
        (PAPERTRADE_NATIVE_SEND_TABLE,),
        (PAPERTRADE_NATIVE_SEND_TABLE, PAPERTRADE_OPENING_DISPATCH_TABLE),
        (
            PAPERTRADE_NATIVE_SEND_TABLE,
            PAPERTRADE_OPENING_DISPATCH_TABLE,
            RECOVERED_OPENING_FACTS_TABLE,
        ),
    ],
)
def test_existing_opening_store_upgrades_dispatch_state_without_changing_its_identity(
    predecessor,
    missing_tables,
):
    directory, before = predecessor
    database = directory / "runner.sqlite3"
    original = RunnerFactOutbox(database)
    snapshot = original.platform_storage_snapshot()
    with original._connect() as connection:
        for table in missing_tables:
            connection.execute(f"DROP TRIGGER {OPENING_EXTENSION_MARKERS[table]}")
            connection.execute(f"DROP TABLE {table}")

    reopened = RunnerFactOutbox(database)
    assert reopened.platform_storage_snapshot() == snapshot
    with reopened._connect() as connection:
        assert (
            connection.execute(f"SELECT count(*) FROM {PAPERTRADE_NATIVE_SEND_TABLE}").fetchone()[0]
            == 0
        )
        assert (
            connection.execute(
                f"SELECT count(*) FROM {PAPERTRADE_OPENING_DISPATCH_TABLE}"
            ).fetchone()[0]
            == 0
        )
        assert (
            connection.execute(f"SELECT count(*) FROM {RECOVERED_OPENING_FACTS_TABLE}").fetchone()[
                0
            ]
            == 0
        )
        assert [
            base64.b64encode(row[0]).decode()
            for row in connection.execute(
                "SELECT payload FROM runner_fact_outbox ORDER BY source_seq_start"
            )
        ] == before["outbox"]


@pytest.mark.parametrize("table", [PAPERTRADE_OPENING_DISPATCH_TABLE, PAPERTRADE_NATIVE_SEND_TABLE])
def test_registered_dispatch_table_cannot_be_recreated_after_loss(tmp_path, table):
    database = tmp_path / "runner.sqlite3"
    outbox = RunnerFactOutbox(database)
    with outbox._connect() as connection:
        connection.execute(f"DROP TABLE {table}")
    with pytest.raises(PlatformFenceError, match="platform_storage_schema_differs"):
        RunnerFactOutbox(database)
    with sqlite3.connect(database) as connection:
        assert (
            connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table,),
            ).fetchone()
            is None
        )


def test_native_send_history_can_accept_one_receipt_and_is_counted(predecessor):
    directory, _ = predecessor
    outbox = RunnerFactOutbox(directory / "runner.sqlite3")
    before = outbox.platform_storage_snapshot()
    table = PAPERTRADE_NATIVE_SEND_TABLE
    with outbox._connect() as connection:
        owner = connection.execute("SELECT owner_id FROM platform_process_bindings").fetchone()[0]
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name=?",
            (PAPERTRADE_NATIVE_SEND_MARKER,),
        ).fetchone()
        arm = ("fixture-instance", "fixture-client-id", owner, "fixture-journal-id", 11, b"binding")
        connection.execute(f"INSERT INTO {table} VALUES(?,?,?,?,?,?,NULL)", arm)
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(f"INSERT OR REPLACE INTO {table} VALUES(?,?,?,?,?,?,NULL)", arm)
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(f"UPDATE {table} SET minimum_revision=12")
        connection.execute(f"UPDATE {table} SET receipt_json=?", (b"receipt",))
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(f"UPDATE {table} SET receipt_json=NULL")
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(f"DELETE FROM {table}")
        assert connection.execute(f"SELECT receipt_json FROM {table}").fetchone()[0] == b"receipt"
    assert outbox.platform_storage_snapshot().mutation_seq == before.mutation_seq + 2


def test_registered_recovered_fill_table_cannot_be_recreated_after_loss(tmp_path):
    database = tmp_path / "runner.sqlite3"
    outbox = RunnerFactOutbox(database)
    with outbox._connect() as connection:
        connection.execute(
            f"INSERT INTO {RECOVERED_OPENING_FACTS_TABLE} VALUES(?,?,?,?)",
            ("fixture-fill", "fixture-instance", b"fixture-scope", b"fixture-debt"),
        )
    with outbox._connect() as connection:
        connection.execute(f"DROP TABLE {RECOVERED_OPENING_FACTS_TABLE}")
        assert (
            connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name=?",
                (RECOVERED_OPENING_FACTS_MARKER,),
            ).fetchone()
            is not None
        )

    with pytest.raises(PlatformFenceError, match="platform_storage_schema_differs"):
        RunnerFactOutbox(database)
    with sqlite3.connect(database) as connection:
        assert (
            connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (RECOVERED_OPENING_FACTS_TABLE,),
            ).fetchone()
            is None
        )


@pytest.mark.parametrize(
    "corruption", ["guard", "unknown", "partial", "column", "uuid", "counter", "header"]
)
def test_unknown_partial_or_changed_predecessor_is_not_adopted(predecessor, corruption):
    directory, before = predecessor
    database = directory / "runner.sqlite3"
    with sqlite3.connect(database) as connection:
        if corruption == "guard":
            connection.execute("DROP TRIGGER platform_mutation_desired_deployments_insert")
        elif corruption == "unknown":
            connection.execute("CREATE TABLE foreign_state(value TEXT)")
        elif corruption == "partial":
            connection.execute("CREATE TABLE runner_opening_permissions(value TEXT)")
        elif corruption == "column":
            connection.execute("ALTER TABLE runner_fact_stream ADD COLUMN foreign_field TEXT")
        elif corruption == "header":
            connection.execute("DELETE FROM runner_state_schema")
        else:
            guard = connection.execute(
                "SELECT sql FROM sqlite_master WHERE name='platform_store_identity_immutable'"
            ).fetchone()[0]
            connection.execute("DROP TRIGGER platform_store_identity_immutable")
            connection.execute("PRAGMA ignore_check_constraints=ON")
            if corruption == "uuid":
                connection.execute("UPDATE runner_store_identity SET store_id='not-a-uuid'")
            else:
                connection.execute("UPDATE runner_store_identity SET mutation_seq=-1")
            connection.execute(guard)
    with pytest.raises(PlatformFenceError, match="schema_differs|identity_invalid"):
        RunnerFactOutbox(database)
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT store_id FROM runner_store_identity").fetchone()[0] == (
            "not-a-uuid" if corruption == "uuid" else before["store_id"]
        )
        assert connection.execute("SELECT count(*) FROM runner_fact_outbox").fetchone()[0] == 1
        assert (
            connection.execute(
                "SELECT count(*) FROM sqlite_master WHERE name='runner_opening_acknowledgements'"
            ).fetchone()[0]
            == 0
        )


def test_failed_upgrade_rolls_back_ddl_and_retries_the_same_registered_store(
    predecessor, monkeypatch
):
    directory, before = predecessor
    database = directory / "runner.sqlite3"
    connect = RunnerFactOutbox._connect

    def fail_second_table(self):
        connection = connect(self)
        connection.set_authorizer(
            lambda action, name, *_: (
                sqlite3.SQLITE_DENY
                if action == sqlite3.SQLITE_CREATE_TABLE and name == "runner_opening_permissions"
                else sqlite3.SQLITE_OK
            )
        )
        return connection

    with monkeypatch.context() as patch:
        patch.setattr(RunnerFactOutbox, "_connect", fail_second_table)
        with pytest.raises(sqlite3.DatabaseError, match="authorized"):
            RunnerFactOutbox(database)
    with sqlite3.connect(database) as connection:
        assert (
            connection.execute(
                "SELECT count(*) FROM sqlite_master WHERE name LIKE 'runner_opening_%' AND name NOT IN ('runner_opening_gate','runner_opening_release_inbox','runner_opening_release_one_pending')"
            ).fetchone()[0]
            == 0
        )
        assert (
            connection.execute("SELECT mutation_seq FROM runner_store_identity").fetchone()[0]
            == before["mutation_seq"]
        )
    assert (
        str(RunnerFactOutbox(database).platform_storage_snapshot().store_id) == before["store_id"]
    )


async def test_legacy_runner_recovers_its_signed_desired_without_an_opening_capability(predecessor):
    from custos.core.engine_protocol import EngineLifecycleAuthority
    from custos.core.runner_fact import runner_fact_capability_shape
    from custos.engines.nautilus.platform_account_identity import resolve_platform_account_identity
    from custos.engines.nautilus.venue_binance import build_exec_client_config_sandbox

    directory, before = predecessor
    _, store = _runner_fact_store(directory / "runner.sqlite3")
    desired = await store.load_durable_desired_command(UUID(before["instance_id"]))
    authority = EngineLifecycleAuthority.from_verified_command(desired)
    assert store.load_opening_gate_state_sync(authority) == "awaiting_release"
    projectors, contracts = runner_fact_capability_shape()
    assert (
        "RunnerOpeningReleaseFact.v1" not in projectors
        and "opening_release" not in contracts["risk"]
    )
    context = store.platform_process_snapshot(authority).context
    account = resolve_platform_account_identity(
        context, build_exec_client_config_sandbox(context.spec, {}, ["1 USDT"])
    )
    registry = PlatformProcessRegistry.open_registered(
        PlatformAuthorityBinding(
            directory / "authority", UUID(before["registry_id"]), UUID(before["host_scope_id"])
        )
    )
    lease = None
    try:
        lease = registry.claim_closed(store, account)
        lease.assert_current()
        assert store.load_opening_gate_state_sync(authority, lease) == "awaiting_release"
    finally:
        if lease is not None:
            lease.close()
        registry.close()


@pytest.mark.parametrize(
    "older_tables",
    [
        (),
        (PAPERTRADE_NATIVE_SEND_TABLE,),
        (PAPERTRADE_NATIVE_SEND_TABLE, PAPERTRADE_OPENING_DISPATCH_TABLE),
    ],
)
@pytest.mark.parametrize("first_missing", range(len(RUNNER_STATE_EXTENSION_STEPS)))
def test_a_store_from_before_a_later_table_upgrades_and_starts(
    tmp_path, older_tables, first_missing
):
    missing = [table for step in RUNNER_STATE_EXTENSION_STEPS[first_missing:] for table in step]
    database = tmp_path / "runner.sqlite3"
    _runner_fact_store(database)
    original = RunnerFactOutbox(database)
    snapshot = original.platform_storage_snapshot()
    with original._connect() as connection:
        # Dropping a table drops its mutation triggers with it: what remains is the
        # shape a runner wrote before the table existed.
        for table in missing:
            connection.execute(f"DROP TABLE {table}")
        for table in older_tables:
            connection.execute(f"DROP TRIGGER {OPENING_EXTENSION_MARKERS[table]}")
            connection.execute(f"DROP TABLE {table}")

    _, store = _runner_fact_store(database)

    reopened = RunnerFactOutbox(database)
    assert reopened.platform_storage_snapshot() == snapshot
    with reopened._connect() as connection:
        for table in missing:
            assert connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
            triggers = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name=?", (table,)
                )
            }
            assert triggers == {
                f"platform_mutation_{table}_{operation}"
                for operation in ("insert", "update", "delete")
            }
    assert store is not None


def test_a_store_that_lost_an_older_table_but_has_a_newer_one_is_not_adopted(tmp_path):
    database = tmp_path / "runner.sqlite3"
    _runner_fact_store(database)
    with RunnerFactOutbox(database)._connect() as connection:
        connection.execute(f"DROP TABLE {REFUSAL_PENDING_STOP_TABLE}")
    with pytest.raises(PlatformFenceError):
        _runner_fact_store(database)
