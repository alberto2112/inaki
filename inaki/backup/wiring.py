"""Factory of the backup module: the only file here allowed to import ``inaki.config``.

The redaction policy is ``inaki.config``'s (``is_secret_path`` over the schema's
``secret`` marks): the backup module receives it as a predicate and never re-implements
it — two policies would be one of them leaking credentials the day someone touches only
the other.
"""

from __future__ import annotations

from pathlib import Path

from inaki.backup.jobs import BackupJobs
from inaki.backup.tools.backup_tool import BackupOperations, BackupTool, FileSender
from inaki.backup.use_cases.export_backup import ExportBackupUseCase


def build_export_backup() -> ExportBackupUseCase:
    from inaki.config.introspection import secret_paths
    from inaki.config.use_cases.show_effective import is_secret_path

    patterns = secret_paths()
    return ExportBackupUseCase(is_secret=lambda path: is_secret_path(path, patterns))


def build_backup_jobs(home: Path) -> BackupJobs:
    """The daemon's export jobs: ONE per process (``run_daemon_mode``), never per reload."""
    return BackupJobs(home, build_export_backup())


def build_backup_tool(service: BackupOperations, sender: FileSender | None = None) -> BackupTool:
    return BackupTool(service, sender)
