"""Entry point del CLI ``inaki`` — composition root de los comandos.

Cada comando vive en su módulo (``init``, ``chat``, ``daemon``, ``admin``, ``tool``, ``send``,
``scheduler``, ``knowledge``, ``service``, ``users``, ``backup``, ``agents``,
``sessions``, ``history``, ``memory``, ``status``, ``logs``) y se registra acá. Los helpers compartidos están en
``_common``; el bootstrap del daemon en ``inaki.app``.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

import typer

from inaki import __version__
from inaki.channels import register_installed_channels
from inaki.cli import admin, chat, config_web, daemon, init, logs, send, status, tool
from inaki.cli._common import reject_remote
from inaki.cli.chat import invoke_default_chat, invoke_task
from inaki.cli.agents import agents_app
from inaki.cli.backup import backup_app
from inaki.cli.history import history_app
from inaki.cli.knowledge import knowledge_app
from inaki.cli.memory import memory_app
from inaki.cli.scheduler import scheduler_app
from inaki.cli.service import service_app
from inaki.cli.sessions import sessions_app
from inaki.cli.users import users_app
from inaki.cli.gateway import gateway_app
from inaki.config.cli import config_app
from inaki.config.home import set_inaki_home
from inaki.observability import set_debug_override

app = typer.Typer(
    name="inaki",
    help="Inaki — asistente personal agentico",
    invoke_without_command=True,
    no_args_is_help=False,
)


def _version_callback(value: bool) -> None:
    if value:
        print(f"inaki {__version__}")
        raise typer.Exit()


@config_app.callback()
def _config_group(ctx: typer.Context) -> None:
    # Acá y no en inaki/config/cli.py: el módulo config no puede importar inaki.cli.
    reject_remote(ctx, "config")


app.add_typer(scheduler_app, name="scheduler", help="Tareas programadas")
app.add_typer(knowledge_app, name="knowledge", help="Fuentes de conocimiento (sin daemon)")
# `config web` monta un canal: es del composition root, no de inaki/config.
config_app.command("web")(config_web.web)
app.add_typer(config_app, name="config", help="Inspeccionar y editar la configuración efectiva")
app.add_typer(service_app, name="service", help="Instalar o quitar la unidad systemd")
app.add_typer(users_app, name="users", help="Alta y administración de usuarios (sin daemon)")
app.add_typer(gateway_app, name="gateway", help="Canal gateway: huella del certificado TLS")
app.add_typer(sessions_app, name="sessions", help="Sesiones del gateway (sin daemon)")
app.add_typer(history_app, name="history", help="Historial de conversaciones (solo lectura)")
app.add_typer(memory_app, name="memory", help="Recuerdos de los agentes (sin daemon)")
app.add_typer(agents_app, name="agents", help="Agentes: avatar (sin daemon)")
app.add_typer(backup_app, name="backup", help="Copias de seguridad de la instancia (sin daemon)")

app.command()(init.init)
app.command()(chat.chat)
app.command()(daemon.daemon)
app.command()(status.status)
app.command()(logs.logs)
app.command()(admin.inspect)
app.command()(admin.reload)
app.command(name="gen-docs", hidden=True)(admin.gen_docs)
app.command()(admin.consolidate)
app.command()(tool.tool)
app.command()(send.send)


@app.callback()
def _root(
    ctx: typer.Context,
    version: Optional[bool] = typer.Option(
        None,
        "--version",
        "-V",
        callback=_version_callback,
        is_eager=True,
        help="Muestra la versión y sale.",
    ),
    home: Optional[Path] = typer.Option(
        None,
        "--home",
        metavar="DIR",
        envvar="INAKI_HOME",
        help="Raíz del home de la instancia (default: ~/.inaki). Reancla config, data, "
        "secret.key y tool_config. Una 2ª instancia aislada usa otro --home/INAKI_HOME.",
    ),
    remote: Optional[str] = typer.Option(
        None,
        "--remote",
        metavar="URL",
        envvar="INAKI_REMOTE",
        help="URL del admin server de un daemon remoto (ej: http://raspi.local:6497). "
        "Si se omite, usa el daemon local configurado en admin.host/port. Solo lo admiten chat, "
        "--task, inspect, reload, consolidate, tool y send.",
    ),
    remote_key: Optional[str] = typer.Option(
        None,
        "--remote-key",
        metavar="KEY",
        envvar="INAKI_REMOTE_KEY",
        help="Auth key del daemon remoto. Si se omite, usa admin.auth_key del config local.",
    ),
    task: Optional[str] = typer.Option(
        None,
        "--task",
        metavar="TASK",
        help="Ejecuta una tarea oneshot y devuelve el resultado por stdout (sin persistir historial).",
    ),
    channel: Optional[str] = typer.Option(
        None,
        "--channel",
        metavar="CHANNEL",
        help=(
            "Canal del scope de historial a cargar para --task (ej. 'telegram'). "
            "Both-or-none con --chat-id."
        ),
    ),
    chat_id: Optional[str] = typer.Option(
        None,
        "--chat-id",
        metavar="CHAT_ID",
        help=(
            "ID del chat dentro del canal (ej. id de grupo de Telegram). "
            "Para IDs negativos usar la forma `--chat-id=-1001234567890` (con '='), "
            "porque Click confunde el '-' inicial con una flag corta."
        ),
    ),
    debug: bool = typer.Option(
        False,
        "--debug",
        help="Modo diagnóstico para ESTE arranque: nivel DEBUG y trazas de turno en "
        "<home>/debug/turns/. Gana sobre app.debug del YAML.",
    ),
) -> None:
    """Inaki — asistente personal agentico."""
    ctx.ensure_object(dict)
    # Los canales instalados registran su sección de config ANTES de cargar nada.
    register_installed_channels()
    if debug:
        set_debug_override(True)
    if home is not None:
        set_inaki_home(home)
        # Propagar a env: los procesos hijos (shell_exec, comandos de tools) heredan
        # el mismo home que este proceso.
        os.environ["INAKI_HOME"] = str(home)
    ctx.obj["remote_url"] = remote
    ctx.obj["remote_key"] = remote_key
    if ctx.invoked_subcommand is None:
        if task:
            invoke_task(remote, remote_key, None, task, channel=channel, chat_id=chat_id)
        else:
            invoke_default_chat(remote, remote_key)
