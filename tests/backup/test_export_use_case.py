"""``ExportBackupUseCase`` over a hand-made plan: name, collisions, lock, space, leftovers."""

from __future__ import annotations

import shutil
import stat
import zipfile
from collections import namedtuple
from datetime import datetime, timezone
from pathlib import Path

import pytest

from inaki.backup.domain import ExportPlan, FileSource, TreeSource
from inaki.backup.lock import backup_lock
from inaki.backup.use_cases.export_backup import ExportBackupUseCase, _home_tag
from inaki.shared.errors import BackupCancelledError, BackupError, BackupInProgressError

NOW = datetime(2026, 12, 19, 15, 4, 5, tzinfo=timezone.utc)


def _plan(home: Path, **kwargs: object) -> ExportPlan:
    note = home / "note.md"
    note.write_text("hola")
    defaults: dict[str, object] = {
        "home": home,
        "output_dir": home / "backups",
        "host": "pi",
        "inaki_version": "9.9.9",
        "roots": {"home": str(home)},
        "files": [FileSource("include", note, "note.md")],
    }
    defaults.update(kwargs)
    return ExportPlan(**defaults)  # type: ignore[arg-type]


def _use_case() -> ExportBackupUseCase:
    return ExportBackupUseCase(is_secret=lambda path: False, clock=lambda: NOW)


def test_name_uses_host_and_local_time_and_a_second_export_gets_a_suffix(tmp_path: Path) -> None:
    plan = _plan(tmp_path)
    stamp = f"{NOW.astimezone():%Y%m%d-%H%M%S}"

    first = _use_case().execute(plan)
    second = _use_case().execute(plan)

    assert first.path.name == f"inaki-backup-pi-{stamp}.zip"
    assert second.path.name == f"inaki-backup-pi-{stamp}-2.zip"
    assert zipfile.ZipFile(first.path).read("note.md") == b"hola"
    assert stat.S_IMODE((tmp_path / "backups").stat().st_mode) == 0o700


def test_a_running_export_blocks_a_second_one(tmp_path: Path) -> None:
    plan = _plan(tmp_path)
    with backup_lock(tmp_path):
        with pytest.raises(BackupInProgressError, match="en curso"):
            _use_case().execute(plan)
    assert list((tmp_path / "backups").iterdir()) == []


def test_not_enough_space_aborts_before_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(shutil, "disk_usage", lambda path: usage(10, 10, 0))
    with pytest.raises(BackupError, match="espacio"):
        _use_case().execute(_plan(tmp_path))
    assert list((tmp_path / "backups").iterdir()) == []


def test_leftovers_of_a_killed_export_are_removed(tmp_path: Path) -> None:
    out = tmp_path / "backups"
    tag = _home_tag(tmp_path)
    (out / f".staging-{tag}-abc").mkdir(parents=True)
    (out / f".staging-{tag}-abc" / "0.db.raw").write_text("unscrubbed")
    (out / f".inaki-backup-pi-20260101-000000.zip.{tag}.tmp").write_text("half")
    (out / "mine.txt").write_text("keep")

    result = _use_case().execute(_plan(tmp_path))

    assert sorted(p.name for p in out.iterdir()) == sorted(["mine.txt", result.path.name])


def test_another_instance_export_in_the_same_folder_is_never_touched(tmp_path: Path) -> None:
    usb = tmp_path / "usb"
    other_home = tmp_path / "other"
    other_home.mkdir()
    other = _home_tag(other_home)
    (usb / f".staging-{other}-abc").mkdir(parents=True)
    (usb / f".inaki-backup-pi-20260101-000000.zip.{other}.tmp").write_text("live")
    mine = tmp_path / "mine"
    mine.mkdir()

    with backup_lock(other_home):  # the other instance is exporting right now
        result = _use_case().execute(_plan(mine, output_dir=usb))

    assert sorted(p.name for p in usb.iterdir()) == sorted(
        [
            f".staging-{other}-abc",
            f".inaki-backup-pi-20260101-000000.zip.{other}.tmp",
            result.path.name,
        ]
    )


def test_an_unreadable_folder_is_reported(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "locked").mkdir(parents=True)
    (ws / "locked" / "inner.txt").write_text("x")
    (ws / "ok.txt").write_text("y")
    (ws / "locked").chmod(0)
    try:
        result = _use_case().execute(
            _plan(tmp_path, trees=[TreeSource("workspace", ws, "workspace")])
        )
    finally:
        (ws / "locked").chmod(0o700)
    assert "workspace/ok.txt" in zipfile.ZipFile(result.path).namelist()
    assert any("carpeta" in w and "locked" in w for w in result.warnings)


def test_output_folder_that_is_an_exported_tree_is_refused(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    plan = _plan(tmp_path, output_dir=ws, trees=[TreeSource("workspace", ws, "workspace")])
    with pytest.raises(BackupError, match="carpeta de salida"):
        _use_case().execute(plan)
    assert list(ws.iterdir()) == []


def test_a_file_that_vanished_is_reported_not_fatal(tmp_path: Path) -> None:
    plan = _plan(tmp_path, files=[FileSource("include", tmp_path / "gone.md", "gone.md")])
    result = _use_case().execute(plan)
    assert any("gone.md" in w for w in result.warnings)
    assert "gone.md" not in zipfile.ZipFile(result.path).namelist()


def test_a_cancelled_export_leaves_no_zip_temp_or_staging(tmp_path: Path) -> None:
    big = tmp_path / "big.bin"
    big.write_bytes(b"x" * (3 * 1024 * 1024))
    plan = _plan(tmp_path, files=[FileSource("include", big, "big.bin")])
    polls = 0

    def cancelled() -> bool:
        nonlocal polls
        polls += 1
        return polls > 2  # lets the export start, then stops it inside the 1 MiB chunks

    with pytest.raises(BackupCancelledError):
        _use_case().execute(plan, cancelled=cancelled)

    assert list((tmp_path / "backups").iterdir()) == []


def test_an_export_cancelled_before_it_starts_writes_nothing(tmp_path: Path) -> None:
    with pytest.raises(BackupCancelledError):
        _use_case().execute(_plan(tmp_path), cancelled=lambda: True)
    assert list((tmp_path / "backups").iterdir()) == []
