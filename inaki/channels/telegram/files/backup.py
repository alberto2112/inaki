"""How ``telegram_files.db`` is cut for a backup: only the selected agents' rows."""

from __future__ import annotations

from inaki.shared.backup_spec import DatabaseSpec, TableRule

TELEGRAM_FILES_BACKUP_SPEC = DatabaseSpec(
    kind="telegram_files",
    tables=(TableRule("telegram_files", keep="agent_id IN (SELECT id FROM sel.agents)"),),
)
