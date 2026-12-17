"""Texto plano de tareas programadas para los slashes ``/scheduler`` de los canales."""

from __future__ import annotations

from inaki.scheduler.domain.task import ScheduledTask


def format_task_list(tasks: list[ScheduledTask]) -> str:
    lines = ["Tareas programadas:", ""]
    for t in tasks:
        flag = "✓" if t.enabled else "✗"
        next_run = t.next_run.isoformat() if t.next_run else "-"
        lines.append(
            f"{flag} [{t.id}] {t.name}\n"
            f"   kind={t.task_kind.value}, trigger={t.trigger_type.value}, next={next_run}"
        )
    return "\n".join(lines)


def format_task_detail(task: ScheduledTask) -> str:
    lines = [
        f"Tarea {task.id} — {task.name}",
        f"Descripción: {task.description or '-'}",
        f"Kind: {task.task_kind.value}",
        f"Trigger: {task.trigger_type.value}",
        f"Schedule: {task.schedule}",
        f"Enabled: {'sí' if task.enabled else 'no'}",
        f"Status: {task.status.value}",
        f"Next run: {task.next_run.isoformat() if task.next_run else '-'}",
        f"Last run: {task.last_run.isoformat() if task.last_run else '-'}",
    ]
    if task.executions_remaining is not None:
        lines.append(f"Executions remaining: {task.executions_remaining}")
    return "\n".join(lines)
