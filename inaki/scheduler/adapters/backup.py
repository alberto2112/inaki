"""What ``scheduler.db`` must shed before it travels in a backup without sensitive data.

- Builtin tasks (id < ``USER_TASK_ID_START``) never travel: the destination creates its own
  at startup, and their ids are assigned by agent order, so a copied one could land on a
  different agent there.
- ``shell_exec`` tasks carry a command (and maybe ``env_vars``) and ``webhook`` tasks carry
  a URL, headers and body where credentials usually live (``/bot<token>/``, Slack and
  Discord hook URLs, ``?token=``): credentials the schema cannot mark. They travel only in
  the sensitive tier.

Each removed task takes its ``task_logs`` with it, and so do the logs of tasks that no
longer exist (a deleted ``shell_exec`` task leaves its output behind).
"""

from __future__ import annotations

import sqlite3

from inaki.scheduler.domain.task import USER_TASK_ID_START, TriggerType


_SECRET_CARRIERS = frozenset({TriggerType.SHELL_EXEC.value, TriggerType.WEBHOOK.value})


def scrub_scheduler_for_backup(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """Removes builtin and credential-carrying tasks from a SNAPSHOT of ``scheduler.db``."""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'scheduled_tasks'"
    ).fetchone()
    if exists is None:
        return []
    builtin: list[int] = []
    secret: list[int] = []
    for task_id, trigger_type in conn.execute(
        "SELECT id, trigger_type FROM scheduled_tasks ORDER BY id"
    ).fetchall():
        if task_id < USER_TASK_ID_START:
            builtin.append(task_id)
        elif trigger_type in _SECRET_CARRIERS:
            secret.append(task_id)
    has_logs = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'task_logs'"
    ).fetchone()
    for task_id in builtin + secret:
        if has_logs:
            conn.execute("DELETE FROM task_logs WHERE task_id = ?", (task_id,))
        conn.execute("DELETE FROM scheduled_tasks WHERE id = ?", (task_id,))
    orphans = 0
    if has_logs:
        orphans = conn.execute(
            "DELETE FROM task_logs WHERE task_id NOT IN (SELECT id FROM scheduled_tasks)"
        ).rowcount
    notes: list[tuple[str, str]] = []
    if builtin:
        notes.append((f"{len(builtin)} tarea(s) builtin (el destino crea las suyas)", "nunca"))
    if secret:
        ids = ", ".join(str(i) for i in secret)
        notes.append((f"tarea(s) {ids}: comando o webhook con posibles credenciales", "sensible"))
    if orphans:
        notes.append((f"{orphans} registro(s) de tareas que ya no existen", "nunca"))
    return notes
