"""Expiry of the backups the instance keeps in ``<home>/backups``.

A backup expires ``days`` after it was written (its mtime) and is deleted by the next
export. Only final names of this module's archives (``inaki-backup-*.zip``) are touched:
never a ``.staging-*`` folder or a ``.tmp`` file (a live export may own them), never the
``jobs/`` folder, never a symlink (it could point anywhere). The caller holds the backup
lock, so no export of this home is writing meanwhile.
"""

from __future__ import annotations

import logging
import re
import stat
from datetime import datetime, timedelta
from pathlib import Path

from inaki.backup.domain import BACKUPS_DIRNAME
from inaki.backup.lock import backup_lock

logger = logging.getLogger(__name__)

BACKUP_NAME = re.compile(r"^inaki-backup-[A-Za-z0-9._-]+\.zip$")


def expiry_of(created: datetime, days: int) -> datetime | None:
    """When a backup made at ``created`` expires; ``None`` when retention is off."""
    return created + timedelta(days=days) if days > 0 else None


def purge_expired(output_dir: Path, *, days: int, now: datetime) -> list[Path]:
    """Deletes the backups of ``output_dir`` older than ``days``; returns what it deleted.

    ``days <= 0`` deletes nothing. A file that cannot be read or deleted is skipped with a
    warning: retention never makes an export fail.
    """
    if days <= 0 or not output_dir.is_dir():
        return []
    limit = (now - timedelta(days=days)).timestamp()
    deleted: list[Path] = []
    for entry in sorted(output_dir.iterdir()):
        if not BACKUP_NAME.match(entry.name):
            continue
        try:
            info = entry.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_mtime > limit:
                continue
            entry.unlink()
        except OSError as exc:
            logger.warning("Retención: no pude borrar %s (%s)", entry.name, exc.strerror or exc)
            continue
        deleted.append(entry)
    if deleted:
        logger.info("Retención: %d copia(s) caducada(s) borrada(s)", len(deleted))
    return deleted


def purge_home_backups(home: Path, output_dir: Path, *, days: int, now: datetime) -> list[Path]:
    """Retention for an export about to write into ``output_dir`` (the CLI's path).

    Only the instance's own ``<home>/backups`` is purged: an ``--output`` folder of the
    user's is theirs, and its ZIPs may not even be from this instance. Under the backup
    lock, so it never races an export of the daemon; released before the export takes it.
    """
    folder = (home.resolve() / BACKUPS_DIRNAME).resolve()
    if days <= 0 or output_dir.resolve() != folder:
        return []
    with backup_lock(home):
        return purge_expired(folder, days=days, now=now)
