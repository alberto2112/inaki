"""Names of the harness-global databases that have no config key of their own.

They live in ``app.data_dir`` (see ``data-dir``). One definition shared by the assembler,
which opens them, and the backup plan, which packs them: two copies of a file name drift
and a backup silently misses a database.
"""

from __future__ import annotations

from pathlib import Path

from inaki.config.schema.root import GlobalConfig

BACKGROUND_TASKS_DB = "background_tasks.db"
FACES_DB = "faces.db"
TELEGRAM_FILES_DB = "telegram_files.db"


def data_db_path(global_cfg: GlobalConfig, filename: str) -> str:
    """A harness-global database with no key of its own: it lives in ``app.data_dir``.

    NEVER derived from an agent's config: it used to hang off the first loaded agent's
    ``history.db``, and moving that file moved these databases in silence.
    """
    return str(Path(global_cfg.app.data_dir) / filename)
