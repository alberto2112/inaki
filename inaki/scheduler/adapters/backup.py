"""How ``scheduler.db`` is cut for a backup.

- Builtin tasks (id < ``USER_TASK_ID_START``) never travel: the destination creates its own
  at startup, and their ids are assigned by agent order, so a copied one could land on a
  different agent there.
- ``shell_exec`` tasks carry a command (and maybe ``env_vars``) and ``webhook`` tasks carry
  a URL, headers and body where credentials usually live (``/bot<token>/``, Slack and
  Discord hook URLs, ``?token=``): credentials the schema cannot mark. They travel only in
  the sensitive tier.
- When cutting, a task belongs to its ACTING agent: ``payload.agent_id`` when non-empty,
  else ``created_by`` (a cronista creating tasks on behalf of another agent).

Each removed task takes its ``task_logs`` with it, and so do the logs of tasks that no
longer exist (a deleted ``shell_exec`` task leaves its output behind). The orphan rule runs
first so those are counted as orphans; it runs again, silent, for the logs of removed tasks.
"""

from __future__ import annotations

from inaki.scheduler.domain.task import USER_TASK_ID_START, TriggerType
from inaki.shared.backup_spec import ClosureQuery, DatabaseSpec, TableRule

_ACTING_AGENT = (
    "COALESCE(NULLIF(CASE WHEN json_valid(trigger_payload) "
    "THEN json_extract(trigger_payload, '$.agent_id') END, ''), created_by)"
)
_ORPHAN_LOGS = "task_id NOT IN (SELECT id FROM scheduled_tasks)"
_SECRET_CARRIERS = (
    f"trigger_type IN ('{TriggerType.SHELL_EXEC.value}', '{TriggerType.WEBHOOK.value}')"
)

SCHEDULER_BACKUP_SPEC = DatabaseSpec(
    kind="scheduler",
    tables=(
        TableRule(
            "task_logs",
            never=_ORPHAN_LOGS,
            never_label="{n} registro(s) de tareas que ya no existen",
        ),
        TableRule(
            "scheduled_tasks",
            never=f"id < {int(USER_TASK_ID_START)}",
            never_label="{n} tarea(s) builtin (el destino crea las suyas)",
            sensitive=_SECRET_CARRIERS,
            sensitive_label="tarea(s) {ids}: comando o webhook con posibles credenciales",
            id_column="id",
            keep=f"{_ACTING_AGENT} IN (SELECT id FROM sel.agents)",
        ),
        TableRule("task_logs", never=_ORPHAN_LOGS),
    ),
    closures=(
        # A selected agent (or the CLI, ``created_by = ''``) created it but no selected
        # agent runs it: the cut follows the acting agent, so the task stays out, and the
        # export says which ones instead of dropping them in silence.
        ClosureQuery(
            "foreign_tasks",
            f"SELECT id FROM scheduled_tasks WHERE id >= {int(USER_TASK_ID_START)} "
            "AND (created_by IN (SELECT id FROM sel.agents) OR COALESCE(created_by, '') = '') "
            f"AND COALESCE({_ACTING_AGENT}, '') NOT IN (SELECT id FROM sel.agents)",
            label="tarea(s) {ids}: las creó un agente elegido o el CLI, pero no las ejecuta "
            "ninguno de los elegidos",
        ),
    ),
)
