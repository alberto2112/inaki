"""One export or import at a time per instance home, across processes.

An ``asyncio.Lock`` would not stop the CLI (another process) nor survive a daemon
reload, so the lock is an advisory ``flock`` on ``<home>/.backup.lock``. The kernel
releases it if the holder dies, so a crash never leaves the home locked.
"""

from __future__ import annotations

import fcntl
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from inaki.shared.errors import BackupInProgressError

LOCK_NAME = ".backup.lock"


@contextmanager
def backup_lock(home: Path) -> Iterator[None]:
    """Holds the exclusive backup lock of ``home`` or fails at once."""
    fd = os.open(home / LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise BackupInProgressError(
                f"Ya hay una exportación o importación en curso en {home}. "
                "Esperá a que termine y volvé a intentarlo."
            ) from exc
        yield
    finally:
        os.close(fd)
