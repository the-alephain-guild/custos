import errno
import json
import os
import sqlite3
import stat
from contextlib import closing

import pytest

from custos.cli.subcommands import main
from custos.core.execution_events import ExecutionEventStore, LocalExecutionRecorder
from custos.core.runtime_authority import RuntimeStorageUnavailable
from custos.local.history_archive import (
    DATABASE_NAME,
    MANIFEST_NAME,
    HistoryArchiveError,
    export_history,
    restore_history,
    verify_history,
)
from tests.test_cex_reconciliation import armed, completed_orders
from tests.test_execution_events import bind_history
from tests.test_execution_events import recording as recording
from tests.test_runtime_authority import account


def refuse(recorder, order):
    recorder.record_local_refusal(
        client_order_id=order,
        instrument_id="BTCUSDT.BINANCE",
        side="BUY",
        reason_code="order_limit_exceeded",
    )


@pytest.fixture
def recorded(recording):
    store, registry, bindings, lease = recording
    recorder = LocalExecutionRecorder(store, lease, configuration_revision=1)
    bind_history(store, lease, recorder)
    refuse(recorder, "entry-1")
    refuse(recorder, "entry-2")
    return store, registry, bindings, lease, recorder


def reclaim(registry, bindings, lease):
    return registry.claim(
        account(),
        run_id=lease.fence.run_id,
        permit_digest="a" * 64,
        expected_authorization_epoch=1,
        stores=bindings,
    )


def lose(store):
    for suffix in ("", "-wal", "-shm"):
        store.path.with_name(store.path.name + suffix).unlink(missing_ok=True)


def test_an_archive_restores_every_event_with_its_source(recorded, tmp_path):
    store, _, _, lease, _ = recorded
    run_id = lease.fence.run_id
    original = store.history(run_id)

    archive = export_history(store.path, tmp_path / "archive")
    assert archive.store_id == store.store_id
    assert archive.revision == 2
    assert [(run.run_id, run.head) for run in archive.runs] == [(run_id, 2)]
    assert verify_history(tmp_path / "archive") == archive

    assert restore_history(tmp_path / "archive", tmp_path / "restored.sqlite3") == archive
    restored = ExecutionEventStore.open(tmp_path / "restored.sqlite3")
    assert restored.history(run_id) == original
    assert restored.identity() == store.identity()


def test_an_archive_of_the_latest_state_lets_the_same_run_continue(recorded, tmp_path):
    store, registry, bindings, lease, _ = recorded
    export_history(store.path, tmp_path / "archive")
    lease.close()
    lose(store)
    restore_history(tmp_path / "archive", store.path)

    with reclaim(registry, bindings, lease) as current:
        reopened = ExecutionEventStore.open(store.path)
        recorder = LocalExecutionRecorder(reopened, current, configuration_revision=1)
        refuse(recorder, "entry-2")
        refuse(recorder, "entry-3")
        history = reopened.history(current.fence.run_id)
        assert [event.sequence for event in history.events] == [1, 2, 3]


def test_an_older_archive_cannot_resume_the_run_it_came_from(recorded, tmp_path):
    store, registry, bindings, lease, recorder = recorded
    export_history(store.path, tmp_path / "archive")
    refuse(recorder, "entry-3")
    lease.close()
    reclaim(registry, bindings, lease).close()
    lose(store)
    restore_history(tmp_path / "archive", store.path)

    with pytest.raises(RuntimeStorageUnavailable):
        reclaim(registry, bindings, lease)


async def test_an_older_archive_of_a_cex_store_is_refused_after_later_coverage(tmp_path):
    from custos.engines.nautilus.cex_recovery import (
        CexRecoveryError,
        CexRecoveryStore,
        reconcile_cex,
    )

    store, source = await armed(tmp_path)
    completed_orders(source)
    archive = export_history(store.path, tmp_path / "archive")
    archived = store.identity()
    assert (archive.store_kind, archive.store_id) == ("cex_recovery", archived.store_id)
    assert archive.revision == archived.sequence
    await reconcile_cex(store, source, now=lambda: source.observed)
    latest = store.identity()
    assert latest.sequence > archived.sequence

    restored = tmp_path / "restored.sqlite3"
    restore_history(tmp_path / "archive", restored)
    with pytest.raises(CexRecoveryError, match="covered revision differs"):
        CexRecoveryStore.open(restored, scope=store.scope, expected=latest)
    assert (
        CexRecoveryStore.open(restored, scope=store.scope, expected=archived).identity() == archived
    )


def test_a_writer_in_progress_neither_blocks_nor_enters_the_archive(recorded, tmp_path):
    store, _, _, lease, _ = recorded
    with closing(sqlite3.connect(store.path, isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute(
            "UPDATE execution_history_run SET head=head+1 WHERE run_id=?",
            (str(lease.fence.run_id),),
        )
        archive = export_history(store.path, tmp_path / "archive")
        writer.execute("ROLLBACK")
    assert archive.runs[0].head == 2


def test_the_archive_is_private_and_self_contained(recorded, tmp_path):
    export_history(recorded[0].path, tmp_path / "archive")
    entries = {path.name: path for path in (tmp_path / "archive").iterdir()}
    assert set(entries) == {DATABASE_NAME, MANIFEST_NAME}
    assert stat.S_IMODE((tmp_path / "archive").stat().st_mode) == 0o700
    assert {stat.S_IMODE(path.stat().st_mode) for path in entries.values()} == {0o600}
    verify_history(tmp_path / "archive")
    assert {path.name for path in (tmp_path / "archive").iterdir()} == set(entries)


def test_a_history_with_a_gap_is_not_archived(recorded, tmp_path):
    store = recorded[0]
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute("DELETE FROM execution_history_event WHERE sequence=1")
    with pytest.raises(RuntimeStorageUnavailable, match="sequence gap"):
        export_history(store.path, tmp_path / "archive")
    assert not (tmp_path / "archive").exists()


def test_a_store_without_bound_history_is_refused(tmp_path):
    store = ExecutionEventStore.initialize(tmp_path / "events.sqlite3")
    with pytest.raises(HistoryArchiveError, match="no bound execution history"):
        export_history(store.path, tmp_path / "archive")
    assert not (tmp_path / "archive").exists()


@pytest.mark.parametrize("name", [DATABASE_NAME, MANIFEST_NAME])
def test_an_archive_with_a_missing_part_is_refused(recorded, tmp_path, name):
    export_history(recorded[0].path, tmp_path / "archive")
    (tmp_path / "archive" / name).unlink()
    with pytest.raises(HistoryArchiveError):
        restore_history(tmp_path / "archive", tmp_path / "restored.sqlite3")
    assert not (tmp_path / "restored.sqlite3").exists()


def test_a_changed_database_is_refused(recorded, tmp_path):
    export_history(recorded[0].path, tmp_path / "archive")
    database = tmp_path / "archive" / DATABASE_NAME
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("UPDATE execution_event SET payload='{}' WHERE sequence=1")
    with pytest.raises(HistoryArchiveError, match="database differs"):
        restore_history(tmp_path / "archive", tmp_path / "restored.sqlite3")
    assert not (tmp_path / "restored.sqlite3").exists()


@pytest.mark.parametrize(
    "change",
    [
        lambda manifest: manifest.update(revision=manifest["revision"] + 1),
        lambda manifest: manifest["runs"][0].update(events_sha256="0" * 64),
        lambda manifest: manifest.update(runs=[]),
        lambda manifest: manifest.update(schema="custos.execution-history-archive.v2"),
        lambda manifest: manifest.update(note="added"),
    ],
)
def test_a_manifest_that_does_not_describe_the_database_is_refused(recorded, tmp_path, change):
    export_history(recorded[0].path, tmp_path / "archive")
    path = tmp_path / "archive" / MANIFEST_NAME
    manifest = json.loads(path.read_text())
    change(manifest)
    path.write_text(json.dumps(manifest))
    with pytest.raises(HistoryArchiveError):
        verify_history(tmp_path / "archive")


def test_the_digest_kept_elsewhere_detects_a_consistent_replacement(recorded, tmp_path):
    store, _, _, _, recorder = recorded
    first = export_history(store.path, tmp_path / "first")
    refuse(recorder, "entry-3")
    second = export_history(store.path, tmp_path / "second")
    assert first.manifest_sha256 != second.manifest_sha256
    verify_history(tmp_path / "second", expected_sha256=second.manifest_sha256)
    with pytest.raises(HistoryArchiveError, match="recorded digest"):
        verify_history(tmp_path / "second", expected_sha256=first.manifest_sha256)


def test_neither_export_nor_restore_replaces_an_existing_path(recorded, tmp_path):
    store, _, _, lease, _ = recorded
    export_history(store.path, tmp_path / "archive")
    before = (tmp_path / "archive" / MANIFEST_NAME).read_bytes()
    with pytest.raises(HistoryArchiveError):
        export_history(store.path, tmp_path / "archive")
    assert (tmp_path / "archive" / MANIFEST_NAME).read_bytes() == before
    with pytest.raises(HistoryArchiveError):
        restore_history(tmp_path / "archive", store.path)
    assert store.history(lease.fence.run_id).head == 2


def test_a_history_longer_than_one_page_is_read_to_its_end(recorded, tmp_path, monkeypatch):
    whole = export_history(recorded[0].path, tmp_path / "whole")
    monkeypatch.setattr("custos.local.history_archive._PAGE", 1)
    assert export_history(recorded[0].path, tmp_path / "paged").runs == whole.runs


def test_a_full_disk_leaves_nothing_that_looks_like_an_archive(recorded, tmp_path, monkeypatch):
    store = recorded[0]
    export_history(store.path, tmp_path / "archive")

    def full(_descriptor):
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    monkeypatch.setattr("custos.local.history_archive.os.fsync", full)
    with pytest.raises(HistoryArchiveError, match="export failed"):
        export_history(store.path, tmp_path / "second")
    with pytest.raises(HistoryArchiveError, match="restore failed"):
        restore_history(tmp_path / "archive", tmp_path / "restored.sqlite3")
    assert not (tmp_path / "second").exists()
    assert not list(tmp_path.glob("restored.sqlite3*"))


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_what_is_left_of_a_lost_store_is_neither_read_nor_removed(recorded, tmp_path, suffix):
    export_history(recorded[0].path, tmp_path / "archive")
    left = tmp_path / ("lost.sqlite3" + suffix)
    left.write_bytes(b"the only trace of later events")
    with pytest.raises(HistoryArchiveError, match="belongs to another store"):
        restore_history(tmp_path / "archive", tmp_path / "lost.sqlite3")
    assert left.read_bytes() == b"the only trace of later events"
    assert not (tmp_path / "lost.sqlite3").exists()


def test_a_linked_source_or_archive_is_refused(recorded, tmp_path):
    store = recorded[0]
    link = tmp_path / "linked.sqlite3"
    link.symlink_to(store.path)
    with pytest.raises(HistoryArchiveError):
        export_history(link, tmp_path / "archive")
    export_history(store.path, tmp_path / "archive")
    database = tmp_path / "archive" / DATABASE_NAME
    moved = database.rename(tmp_path / "moved.sqlite3")
    database.symlink_to(moved)
    with pytest.raises(HistoryArchiveError):
        verify_history(tmp_path / "archive")


def test_the_commands_report_the_archive_and_refuse_without_a_trace(recorded, tmp_path, capsys):
    store = recorded[0]
    archive, restored = tmp_path / "archive", tmp_path / "restored.sqlite3"
    assert (
        main(["local", "history-export", "--store", str(store.path), "--output", str(archive)]) == 0
    )
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "exported"
    assert report["runs"] == 1
    assert report["events"] == 2
    digest = report["manifest_sha256"]

    checked = ["--archive", str(archive), "--expected-sha256", digest]
    assert main(["local", "history-verify", *checked]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "verified"
    assert main(["local", "history-restore", *checked, "--output", str(restored)]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "restored"

    assert main(["local", "history-restore", *checked, "--output", str(restored)]) == 1
    refused = capsys.readouterr()
    assert refused.out == ""
    assert "local history restore refused" in refused.err
    assert "Traceback" not in refused.err
