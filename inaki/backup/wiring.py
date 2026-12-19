"""Factory of the backup module: the only file here allowed to import ``inaki.config``.

The redaction policy is ``inaki.config``'s (``is_secret_path`` over the schema's
``secret`` marks): the backup module receives it as a predicate and never re-implements
it — two policies would be one of them leaking credentials the day someone touches only
the other.
"""

from __future__ import annotations

from inaki.backup.use_cases.export_backup import ExportBackupUseCase


def build_export_backup() -> ExportBackupUseCase:
    from inaki.config.introspection import secret_paths
    from inaki.config.use_cases.show_effective import is_secret_path

    patterns = secret_paths()
    return ExportBackupUseCase(is_secret=lambda path: is_secret_path(path, patterns))
