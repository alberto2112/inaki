"""``purge_expired``: only final backup ZIPs older than the retention go away."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from inaki.backup.retention import expiry_of, purge_expired

NOW = datetime(2026, 12, 19, 12, 0, 0, tzinfo=timezone.utc)


def _aged(path: Path, days: float) -> Path:
    stamp = (NOW - timedelta(days=days)).timestamp()
    os.utime(path, (stamp, stamp), follow_symlinks=False)
    return path


def test_only_expired_backup_zips_are_deleted(tmp_path: Path) -> None:
    old = tmp_path / "inaki-backup-pi-20261201-000000.zip"
    fresh = tmp_path / "inaki-backup-pi-20261218-000000.zip"
    for path in (old, fresh):
        path.write_bytes(b"z")
    _aged(old, 8)
    _aged(fresh, 1)
    # Never touched, however old: a live export's temp and staging, the jobs, foreign files.
    keep = [
        tmp_path / ".inaki-backup-pi-x.zip.abc.tmp",
        tmp_path / "mis-fotos.zip",
        tmp_path / "jobs",
        tmp_path / ".staging-abc-1",
    ]
    keep[0].write_bytes(b"t")
    keep[1].write_bytes(b"f")
    keep[2].mkdir()
    keep[3].mkdir()
    for path in keep:
        _aged(path, 30)
    target = tmp_path / "victim.txt"
    target.write_text("no")
    link = tmp_path / "inaki-backup-pi-link.zip"
    os.symlink(target, link)
    _aged(link, 30)

    deleted = purge_expired(tmp_path, days=7, now=NOW)

    assert deleted == [old]
    assert fresh.exists() and link.is_symlink() and target.exists()
    assert all(path.exists() for path in keep)


def test_zero_days_disables_retention(tmp_path: Path) -> None:
    old = tmp_path / "inaki-backup-pi-1.zip"
    old.write_bytes(b"z")
    _aged(old, 400)
    assert purge_expired(tmp_path, days=0, now=NOW) == []
    assert old.exists()
    assert expiry_of(NOW, 0) is None
    assert expiry_of(NOW, 7) == NOW + timedelta(days=7)


def test_a_missing_folder_is_nothing_to_purge(tmp_path: Path) -> None:
    assert purge_expired(tmp_path / "nope", days=7, now=NOW) == []
