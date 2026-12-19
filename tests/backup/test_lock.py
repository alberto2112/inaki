"""One export or import at a time per home, across processes (flock)."""

from pathlib import Path

import pytest

from inaki.backup.lock import backup_lock
from inaki.shared.errors import BackupInProgressError


def test_second_holder_fails_at_once_and_lock_is_released(tmp_path: Path) -> None:
    with backup_lock(tmp_path):
        with pytest.raises(BackupInProgressError, match="en curso"):
            with backup_lock(tmp_path):
                pass
    with backup_lock(tmp_path):
        pass
