"""The slot checkpoint's format and file: what is written, what is refused, and how.

Each test breaks one rule of the file layer: the format round trip, a refusal kind
of the reader, one directory or file check, the order of the atomic write's steps,
or the single-writer lock.
"""

from __future__ import annotations

import errno
import json
import os
import stat
import tempfile
from decimal import Decimal
from pathlib import Path

import pytest
from custos_toolkit_nautilus.adapter import protective_checkpoint as checkpoint_module
from custos_toolkit_nautilus.adapter.protective_checkpoint import (
    CHECKPOINT_NAME,
    LOCK_NAME,
    Checkpoint,
    CheckpointDirectoryError,
    CheckpointDirectoryUnreadable,
    CheckpointLock,
    CheckpointLocked,
    CheckpointUnreadable,
    OrderRecord,
    PositionRecord,
    ReplacementRecord,
    SectionRecord,
    SlotRecord,
    check_directory,
    decode_checkpoint,
    encode_checkpoint,
    read_checkpoint_file,
    write_checkpoint_file,
)


def _private(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)
    return path


@pytest.fixture
def directory(tmp_path: Path) -> Path:
    resolved = tmp_path.resolve()
    for parent in [resolved, *resolved.parents]:
        mode = parent.lstat().st_mode
        if mode & 0o022 and not (parent.lstat().st_uid == 0 and mode & stat.S_ISVTX):
            pytest.skip(f"the test's temporary directory chain is open to others at {parent}")
    return _private(resolved / "checkpoints")


def _sample(strategy_id: str = "Sample-001", owner: str = "ab12") -> Checkpoint:
    order = OrderRecord(
        order_id="PSab12000000010000000position",
        slot="position",
        side="SELL",
        order_type="STOP_MARKET",
        trigger_price=Decimal("90.10"),
        quantity=Decimal("1.500"),
        leaves=Decimal("1.500"),
        state="live",
        cancel_requested=True,
    )
    section = SectionRecord(
        instrument_id="BTCUSDT-PERP.BINANCE",
        state="open",
        position=PositionRecord(
            side="LONG",
            quantity=Decimal("1.500"),
            average=Decimal("100.1650000000000000000000001"),
            tick=Decimal("0.10"),
        ),
        cycle=36,
        next_sequence=7,
        last_cycle=36,
        slots=(
            SlotRecord(
                name="position",
                kind="position",
                quantity=Decimal("1.500"),
                entry_quantity=Decimal("1.0"),
                entry_average=Decimal("100.1"),
                fallback_average=Decimal("0"),
                carried_bound=None,
                carried_quantity=Decimal("0"),
                stop_price=Decimal("90.10"),
                cost_source="fills",
            ),
        ),
        orders=(order,),
        replacements=(
            ReplacementRecord(
                slot="position",
                incoming="PSab12000000010000001position",
                price=Decimal("91.00"),
                retiring=(order.order_id,),
                started_ns=5,
                queued_price=Decimal("92"),
                queued_loosen_reason="wider swing",
            ),
        ),
        intents=(order,),
        guards=(),
    )
    flat = SectionRecord(
        instrument_id="ETHUSDT-PERP.BINANCE",
        state="quarantined",
        quarantine_reason="an event failed half way",
        quarantined_at="2026-12-20T00:00:00.000000Z",
    )
    return Checkpoint(
        strategy_id=strategy_id,
        owner=owner,
        cycle_floor=36,
        sections=(section, flat),
        write_sequence=3,
        written_at="2026-12-20T00:00:01.000000Z",
    )


# ---- the format ----------------------------------------------------------------------


def test_a_checkpoint_reads_back_exactly_what_was_written() -> None:
    written = _sample()
    read = decode_checkpoint(encode_checkpoint(written), strategy_id="Sample-001", owner="ab12")
    assert read == written
    assert read.write_sequence == 3 and read.written_at == written.written_at
    assert read.sections[0].position is not None
    assert read.sections[0].position.average == Decimal("100.1650000000000000000000001")


def test_quantities_and_prices_are_written_as_decimal_strings() -> None:
    document = json.loads(encode_checkpoint(_sample()))
    section = document["instruments"]["BTCUSDT-PERP.BINANCE"]
    assert section["position"]["average"] == "100.1650000000000000000000001"
    assert section["orders"][0]["trigger_price"] == "90.10"
    assert section["orders"][0]["quantity"] == "1.500"


def test_a_file_of_another_format_version_is_refused_as_such() -> None:
    document = json.loads(encode_checkpoint(_sample()))
    document["format"] = 2
    with pytest.raises(CheckpointUnreadable) as caught:
        decode_checkpoint(json.dumps(document).encode(), strategy_id="Sample-001", owner="ab12")
    assert caught.value.kind == "version"


def test_a_file_that_is_not_a_checkpoint_is_refused_as_unreadable() -> None:
    with pytest.raises(CheckpointUnreadable) as caught:
        decode_checkpoint(b"{not json", strategy_id="Sample-001", owner="ab12")
    assert caught.value.kind == "unreadable"


def test_a_checkpoint_missing_a_field_is_refused_as_unreadable() -> None:
    document = json.loads(encode_checkpoint(_sample()))
    del document["instruments"]["BTCUSDT-PERP.BINANCE"]["orders"][0]["leaves"]
    with pytest.raises(CheckpointUnreadable) as caught:
        decode_checkpoint(json.dumps(document).encode(), strategy_id="Sample-001", owner="ab12")
    assert caught.value.kind == "unreadable"


def test_a_price_that_is_a_number_not_a_string_is_refused() -> None:
    document = json.loads(encode_checkpoint(_sample()))
    document["instruments"]["BTCUSDT-PERP.BINANCE"]["position"]["average"] = 100.165
    with pytest.raises(CheckpointUnreadable) as caught:
        decode_checkpoint(json.dumps(document).encode(), strategy_id="Sample-001", owner="ab12")
    assert caught.value.kind == "unreadable"


def test_another_strategys_file_is_refused_by_its_id() -> None:
    data = encode_checkpoint(_sample(strategy_id="Other-002"))
    with pytest.raises(CheckpointUnreadable) as caught:
        decode_checkpoint(data, strategy_id="Sample-001", owner="ab12")
    assert caught.value.kind == "strategy"


def test_a_file_with_another_owner_digest_is_refused_by_it() -> None:
    data = encode_checkpoint(_sample(owner="zz99"))
    with pytest.raises(CheckpointUnreadable) as caught:
        decode_checkpoint(data, strategy_id="Sample-001", owner="ab12")
    assert caught.value.kind == "owner"


def test_content_compares_without_the_write_sequence_and_time() -> None:
    from dataclasses import replace

    first = _sample()
    again = replace(first, write_sequence=9, written_at="2026-12-21T00:00:00.000000Z")
    assert first.same_content(again)
    moved = replace(first, cycle_floor=37)
    assert not first.same_content(moved)


# ---- the atomic write ----------------------------------------------------------------


def test_a_write_leaves_a_private_file_and_no_temporary(directory: Path) -> None:
    write_checkpoint_file(directory, b"one")
    write_checkpoint_file(directory, b"two")
    assert sorted(p.name for p in directory.iterdir()) == [CHECKPOINT_NAME]
    path = directory / CHECKPOINT_NAME
    assert path.read_bytes() == b"two"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_a_write_syncs_the_file_before_the_rename_and_the_directory_after(
    directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    steps: list[str] = []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd: int) -> None:
        steps.append("fsync-directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "fsync-file")
        real_fsync(fd)

    def replace(src, dst, **kwargs) -> None:
        steps.append("rename")
        real_replace(src, dst, **kwargs)

    monkeypatch.setattr(checkpoint_module.os, "fsync", fsync)
    monkeypatch.setattr(checkpoint_module.os, "replace", replace)
    write_checkpoint_file(directory, b"content")
    assert steps == ["fsync-file", "rename", "fsync-directory"]


def test_every_write_takes_a_temporary_name_of_its_own(
    directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    names: list[str] = []
    real_open = os.open

    def recording_open(path, flags, *args, **kwargs):
        if str(path).endswith(".tmp"):
            names.append(Path(path).name)
            assert flags & os.O_EXCL and flags & os.O_CREAT
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(checkpoint_module.os, "open", recording_open)
    write_checkpoint_file(directory, b"a")
    write_checkpoint_file(directory, b"b")
    assert len(names) == 2 and names[0] != names[1]


def test_a_failed_write_leaves_the_old_file_and_no_temporary(
    directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_checkpoint_file(directory, b"old")

    def full(_fd: int) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(checkpoint_module.os, "fsync", full)
    with pytest.raises(OSError):
        write_checkpoint_file(directory, b"new")
    assert sorted(p.name for p in directory.iterdir()) == [CHECKPOINT_NAME]
    assert (directory / CHECKPOINT_NAME).read_bytes() == b"old"


def _directory_sync_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """Syncing a directory fails; syncing a file still works."""
    real_fsync = os.fsync

    def fsync(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(5, "Input/output error")
        real_fsync(fd)

    monkeypatch.setattr(checkpoint_module.os, "fsync", fsync)


def test_a_replace_whose_directory_sync_fails_says_the_new_file_is_in_place(
    directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_checkpoint_file(directory, b"old")
    _directory_sync_fails(monkeypatch)
    with pytest.raises(checkpoint_module.CheckpointNotDurable):
        write_checkpoint_file(directory, b"new")
    assert sorted(p.name for p in directory.iterdir()) == [CHECKPOINT_NAME]
    assert (directory / CHECKPOINT_NAME).read_bytes() == b"new"


def test_a_write_reaches_the_directory_opened_even_once_its_path_names_another(
    directory: Path,
) -> None:
    opened = checkpoint_module.CheckpointDirectory.open(directory)
    try:
        moved = directory.parent / "moved"
        os.rename(directory, moved)
        _private(directory)
        write_checkpoint_file(opened, b"content")
        assert read_checkpoint_file(opened) == b"content"
    finally:
        opened.close()
    assert (moved / CHECKPOINT_NAME).read_bytes() == b"content"
    assert not (directory / CHECKPOINT_NAME).exists()


def test_a_directory_whose_path_names_another_once_opened_is_refused(
    directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_open = os.open

    def open_then_move(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if flags & os.O_DIRECTORY and Path(path) == directory:
            os.rename(directory, directory.parent / "moved")
            _private(directory)
        return fd

    monkeypatch.setattr(checkpoint_module.os, "open", open_then_move)
    with pytest.raises(CheckpointDirectoryError, match="replaced"):
        checkpoint_module.CheckpointDirectory.open(directory)


# ---- reading the file ----------------------------------------------------------------


def test_no_file_reads_as_none(directory: Path) -> None:
    assert read_checkpoint_file(directory) is None


def test_a_checkpoint_that_is_a_link_is_refused(directory: Path, tmp_path: Path) -> None:
    target = tmp_path / "elsewhere.json"
    target.write_bytes(b"{}")
    target.chmod(0o600)
    (directory / CHECKPOINT_NAME).symlink_to(target)
    with pytest.raises(CheckpointDirectoryError):
        read_checkpoint_file(directory)


def test_a_checkpoint_writable_by_its_group_is_refused(directory: Path) -> None:
    path = directory / CHECKPOINT_NAME
    path.write_bytes(b"{}")
    path.chmod(0o620)
    with pytest.raises(CheckpointDirectoryError, match="writable by group"):
        read_checkpoint_file(directory)


def test_a_checkpoint_of_another_user_is_refused(directory: Path) -> None:
    path = directory / CHECKPOINT_NAME
    path.write_bytes(b"{}")
    path.chmod(0o600)
    with pytest.raises(CheckpointDirectoryError, match="another user"):
        read_checkpoint_file(directory, uid=os.geteuid() + 1)


def test_a_checkpoint_that_is_not_a_regular_file_is_refused(directory: Path) -> None:
    (directory / CHECKPOINT_NAME).mkdir(mode=0o700)
    with pytest.raises(CheckpointDirectoryError, match="not a regular file"):
        read_checkpoint_file(directory)


def test_a_checkpoint_is_judged_by_what_was_opened_not_by_its_path(
    directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = directory / CHECKPOINT_NAME
    path.write_bytes(b"{}")
    path.chmod(0o620)
    private = directory / "private.json"
    private.write_bytes(b"{}")
    private.chmod(0o600)
    real_open = os.open

    def open_then_swap(name, flags, *args, **kwargs):
        fd = real_open(name, flags, *args, **kwargs)
        if Path(name).name == CHECKPOINT_NAME:
            # Once opened, the path names a file that would pass.
            os.replace(private, path)
        return fd

    monkeypatch.setattr(checkpoint_module.os, "open", open_then_swap)
    with pytest.raises(CheckpointDirectoryError, match="writable by group"):
        read_checkpoint_file(directory)


# ---- the directory -------------------------------------------------------------------


def test_a_private_directory_is_accepted(directory: Path) -> None:
    assert check_directory(directory) == directory


def test_a_relative_directory_is_refused() -> None:
    with pytest.raises(CheckpointDirectoryError, match="absolute"):
        check_directory("relative/checkpoints")


def test_a_directory_that_does_not_exist_is_refused(directory: Path) -> None:
    with pytest.raises(CheckpointDirectoryError, match="cannot be read"):
        check_directory(directory / "missing")


def test_a_directory_that_is_a_link_is_refused(directory: Path) -> None:
    link = directory.parent / "link"
    link.symlink_to(directory, target_is_directory=True)
    with pytest.raises(CheckpointDirectoryError, match="not a directory"):
        check_directory(link)


def test_a_directory_under_a_link_is_refused(directory: Path) -> None:
    link = directory.parent / "link"
    link.symlink_to(directory.parent, target_is_directory=True)
    with pytest.raises(CheckpointDirectoryError, match="a parent is not a directory"):
        check_directory(link / directory.name)


def test_a_directory_writable_by_its_group_is_refused(directory: Path) -> None:
    directory.chmod(0o770)
    with pytest.raises(CheckpointDirectoryError, match="writable by group or others"):
        check_directory(directory)


def test_a_directory_writable_by_others_is_refused(directory: Path) -> None:
    directory.chmod(0o702)
    with pytest.raises(CheckpointDirectoryError, match="writable by group or others"):
        check_directory(directory)


def test_a_directory_of_another_user_is_refused(directory: Path) -> None:
    with pytest.raises(CheckpointDirectoryError, match="refused: owned by another user"):
        check_directory(directory, uid=os.geteuid() + 1)


def test_a_parent_writable_by_others_is_refused(directory: Path) -> None:
    child = _private(directory / "child")
    directory.chmod(0o777)
    try:
        with pytest.raises(CheckpointDirectoryError, match="a parent is writable"):
            check_directory(child)
    finally:
        directory.chmod(0o700)


def test_a_parent_owned_by_another_user_is_refused(
    directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    child = _private(directory / "child")
    real_lstat = Path.lstat

    def lstat(self: Path) -> os.stat_result:
        value = real_lstat(self)
        if self == directory:
            fields = list(value)
            fields[stat.ST_UID] = os.geteuid() + 1
            return os.stat_result(fields)
        return value

    monkeypatch.setattr(Path, "lstat", lstat)
    with pytest.raises(CheckpointDirectoryError, match="a parent is owned by another user"):
        check_directory(child)


def test_a_sticky_parent_owned_by_root_may_be_open_to_all() -> None:
    root_tmp = Path(os.path.realpath("/tmp"))
    value = root_tmp.lstat()
    if not (value.st_uid == 0 and value.st_mode & stat.S_ISVTX and value.st_mode & 0o002):
        pytest.skip(f"{root_tmp} is not a root-owned sticky directory open to all")
    made = Path(tempfile.mkdtemp(dir=root_tmp, prefix="checkpoint-sticky-"))
    try:
        made.chmod(0o700)
        assert check_directory(made) == made
    finally:
        made.rmdir()


def test_a_sticky_parent_not_owned_by_root_is_no_exception(directory: Path) -> None:
    child = _private(directory / "child")
    directory.chmod(0o1777)
    try:
        with pytest.raises(CheckpointDirectoryError, match="a parent is writable"):
            check_directory(child)
    finally:
        directory.chmod(0o700)


def test_an_existing_checkpoint_writable_by_its_group_refuses_the_directory(
    directory: Path,
) -> None:
    path = directory / CHECKPOINT_NAME
    path.write_bytes(b"{}")
    path.chmod(0o660)
    with pytest.raises(CheckpointDirectoryError, match="writable by group"):
        check_directory(directory)


def test_an_existing_lock_file_writable_by_its_group_refuses_the_directory(
    directory: Path,
) -> None:
    path = directory / LOCK_NAME
    path.write_bytes(b"")
    path.chmod(0o660)
    with pytest.raises(CheckpointDirectoryError, match="writable by group"):
        check_directory(directory)


# ---- what could not be looked at, apart from what is unfit ---------------------------


# A path the system would not show. Asked again, or once somebody saw to it, it may.
_NOT_SHOWN = [errno.EIO, errno.ESTALE, errno.ENOENT, errno.EACCES, errno.EPERM, errno.EMFILE]
# Answers that say what the path is: a link where none may be, or a file for a directory.
_SHOWN = [errno.ELOOP, errno.ENOTDIR, errno.ENAMETOOLONG]


def _lstat_fails(monkeypatch: pytest.MonkeyPatch, at: Path, code: int) -> None:
    real = Path.lstat

    def lstat(self: Path) -> os.stat_result:
        if self == at:
            raise OSError(code, os.strerror(code))
        return real(self)

    monkeypatch.setattr(Path, "lstat", lstat)


def _open_fails(monkeypatch: pytest.MonkeyPatch, name: str, code: int) -> None:
    real = os.open

    def opened(path, *args, **kwargs):
        if Path(path).name == name:
            raise OSError(code, os.strerror(code))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(checkpoint_module.os, "open", opened)


_LOOKS = {
    "the directory": lambda patch, d, code: _lstat_fails(patch, d, code),
    "a parent": lambda patch, d, code: _lstat_fails(patch, d.parent, code),
    "the lock file": lambda patch, d, code: _open_fails(patch, LOCK_NAME, code),
    "the checkpoint": lambda patch, d, code: _open_fails(patch, CHECKPOINT_NAME, code),
}


@pytest.mark.parametrize("fails", _LOOKS.values(), ids=_LOOKS)
@pytest.mark.parametrize("code", [*_NOT_SHOWN, *_SHOWN], ids=errno.errorcode.get)
def test_a_path_that_was_not_shown_is_told_from_one_that_is_unfit(
    directory: Path, monkeypatch: pytest.MonkeyPatch, fails, code
) -> None:
    (directory / CHECKPOINT_NAME).touch(mode=0o600)
    (directory / LOCK_NAME).touch(mode=0o600)
    absent = code == errno.ENOENT and fails in (_LOOKS["the lock file"], _LOOKS["the checkpoint"])
    fails(monkeypatch, directory, code)
    if absent:  # neither has to be there
        assert check_directory(directory) == directory
        return
    with pytest.raises(CheckpointDirectoryError) as refused:
        check_directory(directory)
    assert isinstance(refused.value, CheckpointDirectoryUnreadable) is (code in _NOT_SHOWN)
    assert os.strerror(code) in refused.value.reason


@pytest.mark.parametrize(("code", "unreadable"), [(errno.EIO, True), (errno.ELOOP, False)])
def test_the_files_and_the_directory_opened_are_told_apart_the_same_way(
    directory: Path, monkeypatch: pytest.MonkeyPatch, code, unreadable
) -> None:
    opens = {
        directory.name: lambda: checkpoint_module.CheckpointDirectory.open(directory),
        LOCK_NAME: lambda: CheckpointLock.acquire(directory),
        CHECKPOINT_NAME: lambda: read_checkpoint_file(directory),
    }
    for name, attempt in opens.items():
        with monkeypatch.context() as patch:
            _open_fails(patch, name, code)
            with pytest.raises(CheckpointDirectoryError) as refused:
                attempt()
        assert isinstance(refused.value, CheckpointDirectoryUnreadable) is unreadable


def _a_link_to_nothing(directory: Path) -> Path:
    link = directory / "volume"
    link.symlink_to(directory / "gone", target_is_directory=True)
    return link


def _open_to_others(directory: Path) -> Path:
    level = _private(directory / "shared")
    level.chmod(0o777)
    return level


@pytest.mark.parametrize("missing", ["state", "state/instance"])
@pytest.mark.parametrize(
    ("spoil", "said"),
    [(_a_link_to_nothing, "not a directory"), (_open_to_others, "writable by group or others")],
)
@pytest.mark.parametrize("ask", [check_directory, checkpoint_module.CheckpointDirectory.open])
def test_an_unfit_parent_is_what_is_said_of_a_directory_that_is_not_there(
    directory: Path, spoil, said, missing, ask
) -> None:
    """Nothing that is mounted or made later puts it right."""
    unfit = spoil(directory)
    with pytest.raises(CheckpointDirectoryError, match=f"a parent is {said}") as refused:
        ask(unfit / missing)
    assert type(refused.value) is CheckpointDirectoryError
    assert refused.value.path == str(unfit)


def test_an_unfit_parent_above_one_that_was_not_shown_is_said(
    directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    level = _private(_open_to_others(directory) / "level")
    child = _private(level / "child")
    _lstat_fails(monkeypatch, level, errno.EIO)
    with pytest.raises(CheckpointDirectoryError, match="a parent is writable") as refused:
        check_directory(child)
    assert type(refused.value) is CheckpointDirectoryError


def test_a_parent_that_cannot_be_one_is_said_before_one_that_was_not_shown(
    directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    child = _private(directory / "child")
    _lstat_fails(monkeypatch, child, errno.EIO)
    _lstat_fails(monkeypatch, directory, errno.ELOOP)
    with pytest.raises(CheckpointDirectoryError, match=os.strerror(errno.ELOOP)) as refused:
        check_directory(child)
    assert type(refused.value) is CheckpointDirectoryError


def test_a_sticky_directory_open_to_all_is_a_parent_only() -> None:
    root_tmp = Path(os.path.realpath("/tmp"))
    value = root_tmp.lstat()
    if not (value.st_uid == 0 and value.st_mode & stat.S_ISVTX and value.st_mode & 0o002):
        pytest.skip(f"{root_tmp} is not a root-owned sticky directory open to all")
    with pytest.raises(CheckpointDirectoryError, match="refused: writable by group or others"):
        check_directory(root_tmp)


@pytest.mark.parametrize("ask", [check_directory, checkpoint_module.CheckpointDirectory.open])
def test_a_directory_not_there_under_parents_that_are_fit_may_come(directory: Path, ask) -> None:
    with pytest.raises(CheckpointDirectoryUnreadable, match="No such file") as refused:
        ask(directory / "volume" / "state")
    assert refused.value.path == str(directory / "volume" / "state")


def test_a_directory_that_breaks_a_rule_is_not_called_unreadable(directory: Path) -> None:
    directory.chmod(0o770)
    with pytest.raises(CheckpointDirectoryError) as refused:
        check_directory(directory)
    assert type(refused.value) is CheckpointDirectoryError


# ---- the lock ------------------------------------------------------------------------


def test_the_lock_is_held_by_one_writer_at_a_time(directory: Path) -> None:
    first = CheckpointLock.acquire(directory)
    try:
        with pytest.raises(CheckpointLocked):
            CheckpointLock.acquire(directory)
    finally:
        first.release()
    second = CheckpointLock.acquire(directory)
    second.release()
    assert not second.held


def test_the_lock_file_is_created_private(directory: Path) -> None:
    lock = CheckpointLock.acquire(directory)
    lock.release()
    assert stat.S_IMODE((directory / LOCK_NAME).stat().st_mode) == 0o600


def test_a_lock_file_writable_by_its_group_is_refused(directory: Path) -> None:
    path = directory / LOCK_NAME
    path.write_bytes(b"")
    path.chmod(0o660)
    with pytest.raises(CheckpointDirectoryError, match="writable by group"):
        CheckpointLock.acquire(directory)


def test_a_lock_file_that_is_a_link_is_refused(directory: Path, tmp_path: Path) -> None:
    target = tmp_path / "elsewhere.lock"
    target.write_bytes(b"")
    target.chmod(0o600)
    (directory / LOCK_NAME).symlink_to(target)
    with pytest.raises(CheckpointDirectoryError):
        CheckpointLock.acquire(directory)
