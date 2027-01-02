"""
Scheduler CLI sub-app.

Expone `inaki scheduler <cmd>` para gestionar tareas programadas a través de
la interfaz `ISchedulerUseCase` (ScheduleTaskUseCase). Montado en el CLI via:

    app.add_typer(scheduler_app, name="scheduler", help="Tareas programadas")

Comandos:
  list     — listar todas las tareas (o filtrar habilitadas)
  show     — mostrar una tarea por ID
  edit     — editar una tarea en $EDITOR (YAML round-trip con validación Pydantic)
  enable   — habilitar una tarea
  disable  — deshabilitar una tarea
  rm       — eliminar una tarea (protegidas id < 100 son rechazadas)
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

import typer
import yaml
from pydantic import ValidationError
from rich.console import Console
from rich.table import Table

from inaki.cli._common import reject_remote
from inaki.scheduler.domain.task import ScheduledTask, TaskKind, TaskStatus
from inaki.shared.errors import BuiltinTaskProtectedError, TaskNotFoundError

if TYPE_CHECKING:
    from inaki.scheduler.ports.use_case import ISchedulerUseCase
    from inaki.config import GlobalConfig

# ---------------------------------------------------------------------------
# Sub-app
# ---------------------------------------------------------------------------

scheduler_app = typer.Typer(
    help="Tareas programadas.",
    no_args_is_help=True,
)


@scheduler_app.callback()
def _group(ctx: typer.Context) -> None:
    reject_remote(ctx, "scheduler")


# ---------------------------------------------------------------------------
# Editable fields allowlist — runtime-managed fields are excluded from the editor
# ---------------------------------------------------------------------------

_EDITABLE_FIELDS: set[str] = {
    "name",
    "description",
    "task_kind",
    "trigger_type",
    "trigger_payload",
    "schedule",
    "enabled",
    "executions_remaining",
    "log_enabled",
}

# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _create_lightweight_uc(
    config_dir: Path,
) -> tuple["ISchedulerUseCase", "GlobalConfig"]:
    """Crea ScheduleTaskUseCase con bootstrap mínimo — sin ensamblar el proceso."""
    from inaki.scheduler.adapters.sqlite_repo import SQLiteSchedulerRepo
    from inaki.scheduler.use_cases.schedule_task import ScheduleTaskUseCase
    from inaki.config import load_global_config
    from inaki.config.tolerance import ConfigIssues

    issues = ConfigIssues(echo=True)
    global_config, _ = load_global_config(config_dir, issues=issues)
    repo = SQLiteSchedulerRepo(
        global_config.scheduler.db_filename,
        user_timezone=global_config.user.timezone,
    )
    uc = ScheduleTaskUseCase(repo=repo, on_mutation=lambda: None)
    return uc, global_config


def _notify_daemon_reload(admin_base_url: str, auth_key: str | None) -> None:
    """Notifica al daemon que recargue la caché del scheduler. Silencia todo error."""
    from inaki.cli.client import DaemonClient

    try:
        client = DaemonClient(admin_base_url=admin_base_url, auth_key=auth_key)
        client.scheduler_reload()
    except Exception:
        pass  # Si el daemon no corre, no hay caché que invalidar


def _bootstrap_uc(ctx: typer.Context) -> tuple["ISchedulerUseCase", "GlobalConfig"]:
    """Bootstrap liviano — carga solo config + SQLiteSchedulerRepo + UseCase."""
    from inaki.cli._common import resolve_dirs

    config_dir, _ = resolve_dirs()

    return _create_lightweight_uc(config_dir)


def _bootstrap_daemon_client(ctx: typer.Context) -> Any:
    """Construye el DaemonClient para `run` — necesita el daemon VIVO.

    A diferencia del resto de comandos (bootstrap liviano sobre el repo), `run`
    no ejecuta local: los triggers ``agent_send`` / ``channel_send`` requieren el
    wiring completo del daemon y los canales conectados. Devuelve ``(client, _)``.
    """
    from inaki.cli._common import build_daemon_client, resolve_dirs

    config_dir, _ = resolve_dirs()

    client, _ = build_daemon_client(config_dir)
    return client


def _notify_after_mutation(global_config: "GlobalConfig") -> None:
    """Despierta el loop del daemon tras una mutación desde CLI.

    Sin esto, el daemon (que tiene su propia instancia del scheduler en otro
    proceso) tarda hasta 60s en ver el cambio. Silencioso si no está corriendo.
    """
    admin = global_config.admin
    _notify_daemon_reload(f"http://{admin.host}:{admin.port}", admin.auth_key)


def _run_async(coro: Any) -> Any:
    """Run an async coroutine in the current thread."""
    return asyncio.run(coro)


def _render_table(tasks: list[ScheduledTask]) -> None:
    """Render tasks as a rich table to stdout."""
    table = Table(title=None, show_lines=False)
    for col in ("ID", "Nombre", "Tipo", "Trigger", "Activa", "Próxima"):
        table.add_column(col)
    for t in tasks:
        table.add_row(
            str(t.id),
            t.name,
            t.task_kind.value,
            t.trigger_type.value,
            "sí" if t.enabled else "no",
            t.next_run.isoformat() if t.next_run else "-",
        )
    Console().print(table)


def _render_json(payload: Any) -> None:
    """Dump payload to stdout as indented JSON."""
    typer.echo(json.dumps(payload, indent=2, ensure_ascii=False))


def _dump_editable(task: ScheduledTask) -> str:
    """Return a YAML string with only the editable fields, prefixed by a header comment."""
    header = (
        f"# Editando la tarea {task.id}: guardá y salí del editor para aplicar.\n"
        "# Los campos de runtime (id, status, next_run, last_run, created_at, retry_count)"
        " los maneja el scheduler y no se muestran.\n"
        "# Si cambiás trigger_type, cambiá también trigger_payload.type para que coincidan.\n"
    )
    data = task.model_dump(mode="json", include=_EDITABLE_FIELDS)
    return header + yaml.safe_dump(
        data,
        sort_keys=False,
        default_flow_style=False,
        allow_unicode=True,
    )


def _edit_yaml_loop(
    initial_yaml: str,
    existing_task: ScheduledTask,
) -> Optional[dict[str, Any]]:
    """
    Write initial_yaml to a tempfile, open $EDITOR in a loop (max 3 attempts),
    parse + validate, and return a dict with only the fields whose value changed:
    sending an untouched one would make ``update_task`` re-arm the task.

    Returns None if the file was unchanged.
    Raises typer.Exit on abort, empty file, or exhausted attempts.
    """
    # Write tempfile
    tmp_path: Optional[str] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".yaml",
            delete=False,
            encoding="utf-8",
        ) as fh:
            fh.write(initial_yaml)
            tmp_path = fh.name

        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            editor = os.environ.get("EDITOR", "vi")
            rc = subprocess.call([editor, tmp_path])

            if rc != 0:
                typer.echo("Cancelado.", err=True)
                raise typer.Exit(code=1)

            with open(tmp_path, "r", encoding="utf-8") as fh:
                text = fh.read()

            if not text.strip():
                typer.echo("Error: documento vacío, no se aplicó nada.", err=True)
                raise typer.Exit(code=1)

            # Attempt to parse YAML
            try:
                parsed = yaml.safe_load(text)
            except yaml.YAMLError as exc:
                typer.echo(f"YAML inválido (intento {attempt}/{max_attempts}): {exc}", err=True)
                if attempt < max_attempts:
                    typer.echo("Reabriendo el editor...", err=True)
                    continue
                typer.echo("Error: 3 intentos fallidos, no se aplicó nada.", err=True)
                raise typer.Exit(code=2)

            if not isinstance(parsed, dict):
                typer.echo(
                    f"Error: se esperaba un mapa YAML y llegó {type(parsed).__name__} "
                    f"(intento {attempt}/{max_attempts})",
                    err=True,
                )
                if attempt < max_attempts:
                    typer.echo("Reabriendo el editor...", err=True)
                    continue
                typer.echo("Error: 3 intentos fallidos, no se aplicó nada.", err=True)
                raise typer.Exit(code=2)

            # Merge parsed values on top of existing runtime state, then validate
            merged = {**existing_task.model_dump(), **parsed}
            try:
                validated = ScheduledTask.model_validate(merged)
            except ValidationError as exc:
                flat_errors = "; ".join(
                    f"{'.'.join(str(loc) for loc in e['loc'])}: {e['msg']}" for e in exc.errors()
                )
                typer.echo(
                    f"Error de validación (intento {attempt}/{max_attempts}): {flat_errors}",
                    err=True,
                )
                if attempt < max_attempts:
                    typer.echo("Reabriendo el editor...", err=True)
                    continue
                typer.echo("Error: 3 intentos fallidos, no se aplicó nada.", err=True)
                raise typer.Exit(code=2)

            original = existing_task.model_dump(mode="json", include=_EDITABLE_FIELDS)
            new_values = validated.model_dump(mode="json", include=_EDITABLE_FIELDS)
            edited_fields: dict[str, Any] = {
                k: getattr(validated, k)
                for k in _EDITABLE_FIELDS
                if k in parsed and original[k] != new_values[k]
            }
            return edited_fields or None

        # Should not be reachable (loop exhausts via Exit), but be explicit
        typer.echo("Error: 3 intentos fallidos, no se aplicó nada.", err=True)
        raise typer.Exit(code=2)

    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


@scheduler_app.command("list")
def list_cmd(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Salida JSON"),
    enabled_only: bool = typer.Option(False, "--enabled-only", help="Solo las tareas activas"),
) -> None:
    """Lista las tareas programadas."""
    uc, _ = _bootstrap_uc(ctx)
    try:
        tasks = _run_async(uc.list_tasks())
    except Exception as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1)

    if enabled_only:
        tasks = [t for t in tasks if t.enabled]

    if json_output:
        _render_json([t.model_dump(mode="json") for t in tasks])
    elif not tasks:
        typer.echo("No hay tareas programadas.")
    else:
        _render_table(tasks)


@scheduler_app.command("show")
def show_cmd(
    ctx: typer.Context,
    task_id: int = typer.Argument(..., metavar="ID"),
    json_output: bool = typer.Option(False, "--json", help="Salida JSON"),
) -> None:
    """Muestra el detalle de una tarea."""
    uc, _ = _bootstrap_uc(ctx)
    try:
        task = _run_async(uc.get_task(task_id))
    except TaskNotFoundError:
        typer.echo(f"Error: no existe la tarea {task_id}", err=True)
        raise typer.Exit(code=1)
    except Exception as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1)

    if json_output:
        _render_json(task.model_dump(mode="json"))
    else:
        typer.echo(f"=== Tarea {task.id} ===")
        typer.echo(
            yaml.safe_dump(task.model_dump(mode="json"), sort_keys=False, allow_unicode=True),
            nl=False,
        )


@scheduler_app.command("run")
def run_cmd(
    ctx: typer.Context,
    task_id: int = typer.Argument(..., metavar="ID"),
) -> None:
    """Ejecuta una tarea ahora, sin tocar su agenda. Requiere el daemon.

    La tarea se ejecuta de verdad (envía sus mensajes); lo que no cambia es su estado,
    su próxima ejecución ni las que le quedan. Queda en los logs como trigger=manual.
    """
    from inaki.cli._common import handle_daemon_errors, require_daemon

    client = _bootstrap_daemon_client(ctx)
    require_daemon(client)

    try:
        result = handle_daemon_errors(lambda: client.scheduler_run(task_id))
    except TaskNotFoundError:
        typer.echo(f"Error: no existe la tarea {task_id}", err=True)
        raise typer.Exit(code=1)

    if result.get("success"):
        output = result.get("output")
        if output:
            typer.echo(output)
        typer.echo(f"Tarea {task_id} ejecutada; su agenda no cambió.")
    else:
        typer.echo(f"Error: la tarea {task_id} falló: {result.get('error')}", err=True)
        raise typer.Exit(code=1)


@scheduler_app.command("edit")
def edit_cmd(
    ctx: typer.Context,
    task_id: int = typer.Argument(..., metavar="ID"),
) -> None:
    """Edita una tarea en $EDITOR, como YAML."""
    uc, global_config = _bootstrap_uc(ctx)
    try:
        task = _run_async(uc.get_task(task_id))
    except TaskNotFoundError:
        typer.echo(f"Error: no existe la tarea {task_id}", err=True)
        raise typer.Exit(code=1)
    except Exception as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1)

    initial_yaml = _dump_editable(task)
    edited_fields = _edit_yaml_loop(initial_yaml, task)

    if edited_fields is None:
        typer.echo("Sin cambios.")
        raise typer.Exit(code=0)

    try:
        updated = _run_async(uc.update_task(task_id, **edited_fields))
    except BuiltinTaskProtectedError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1)
    except ValidationError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2)
    except Exception as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1)

    _notify_after_mutation(global_config)
    typer.echo(f"Tarea {task_id} actualizada.")
    if updated.task_kind == TaskKind.ONESHOT and updated.status == TaskStatus.COMPLETED:
        typer.echo("Ya se ejecutó y no se repetirá. Para volver a programarla, cambiá la fecha.")


@scheduler_app.command("enable")
def enable_cmd(
    ctx: typer.Context,
    task_id: int = typer.Argument(..., metavar="ID"),
) -> None:
    """Activa una tarea."""
    uc, global_config = _bootstrap_uc(ctx)
    try:
        _run_async(uc.enable_task(task_id))
    except TaskNotFoundError:
        typer.echo(f"Error: no existe la tarea {task_id}", err=True)
        raise typer.Exit(code=1)
    except Exception as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1)
    _notify_after_mutation(global_config)
    typer.echo(f"Tarea {task_id} activada.")


@scheduler_app.command("disable")
def disable_cmd(
    ctx: typer.Context,
    task_id: int = typer.Argument(..., metavar="ID"),
) -> None:
    """Desactiva una tarea."""
    uc, global_config = _bootstrap_uc(ctx)
    try:
        _run_async(uc.disable_task(task_id))
    except TaskNotFoundError:
        typer.echo(f"Error: no existe la tarea {task_id}", err=True)
        raise typer.Exit(code=1)
    except Exception as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1)
    _notify_after_mutation(global_config)
    typer.echo(f"Tarea {task_id} desactivada.")


@scheduler_app.command("rm")
def rm_cmd(
    ctx: typer.Context,
    task_id: int = typer.Argument(..., metavar="ID"),
) -> None:
    """Borra una tarea. Las internas (id menor que 100) están protegidas."""
    uc, global_config = _bootstrap_uc(ctx)
    try:
        _run_async(uc.delete_task(task_id))
    except BuiltinTaskProtectedError:
        typer.echo(f"Error: la tarea {task_id} es interna y no se puede borrar", err=True)
        raise typer.Exit(code=1)
    except TaskNotFoundError:
        typer.echo(f"Error: no existe la tarea {task_id}", err=True)
        raise typer.Exit(code=1)
    except Exception as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1)
    _notify_after_mutation(global_config)
    typer.echo(f"Tarea {task_id} borrada.")
