"""``inaki sessions`` — las sesiones del gateway, directo contra ``gateway.db`` (sin daemon).

Los mensajes salen del ``history.db`` de cada agente. Marcar deja guardado el evento
``unread.changed``, pero este proceso no puede repartirlo: una app conectada no se entera al
instante (ver ``docs/canal-gateway.md``).
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Awaitable
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn, Optional, TypeVar

import typer

if TYPE_CHECKING:
    from inaki.channels.gateway.session_admin import SessionAdmin, SessionPage, SessionRow

sessions_app = typer.Typer(help="Sesiones del gateway: buscar, listar, mostrar y marcar.")

_T = TypeVar("_T")


class ReadState(str, Enum):
    READ = "read"
    UNREAD = "unread"


_USER = typer.Option(None, "--user", metavar="ID", help="Solo las sesiones de ese usuario.")
_LIMIT = typer.Option(20, "--limit", min=1, help="Máximo de resultados.")
_JSON = typer.Option(False, "--json", help="Salida JSON.")


@sessions_app.callback()
def _group(ctx: typer.Context) -> None:
    if ctx.obj and ctx.obj.get("remote_url"):
        _fail("`inaki sessions` trabaja sobre la instancia local: no admite --remote.")


def _fail(message: str) -> NoReturn:
    typer.echo(f"Error: {message}", err=True)
    raise typer.Exit(code=1)


def _admin(*, with_history: bool = False) -> "SessionAdmin | None":
    """La vista de operador del home de instancia, o ``None`` si aún no hay ``gateway.db``.

    Los ficheros que faltan no se crean: consultar no puede inventar una base vacía.
    """
    from inaki.channels.gateway.config import GatewayListenerConfig
    from inaki.channels.gateway.wiring import build_session_admin
    from inaki.cli._common import resolve_dirs
    from inaki.config import AgentRegistry, load_global_config
    from inaki.config.boundary import config_boundary
    from inaki.config.home import get_inaki_home
    from inaki.memory.wiring import build_history_store

    config_dir, agents_dir = resolve_dirs()
    with config_boundary(str(get_inaki_home())):
        global_cfg, global_raw = load_global_config(config_dir)
        listener = global_cfg.listener("gateway", GatewayListenerConfig) or GatewayListenerConfig()
        agents = AgentRegistry(agents_dir, global_raw).list_all() if with_history else []
    if not Path(listener.db_filename).is_file():
        return None
    histories = {
        cfg.id: build_history_store(cfg)
        for cfg in agents
        if Path(cfg.chat_history.db_filename).is_file()
    }
    return build_session_admin(
        listener.db_filename, histories, retention_hours=listener.event_retention_hours
    )


def _run(coro: Awaitable[_T]) -> _T:
    """Corre la corrutina y convierte los errores esperables en una línea + exit 1."""
    from inaki.channels.gateway.session_admin import AmbiguousSessionError, UnknownSessionError

    try:
        return asyncio.run(coro)  # type: ignore[arg-type]
    except AmbiguousSessionError as exc:
        lines = [f"  {s.session_id}  {_title(s.title)}" for s in exc.candidates]
        _fail("\n".join([str(exc), *lines]))
    except (UnknownSessionError, ValueError) as exc:
        _fail(str(exc))
    except (sqlite3.Error, OSError) as exc:
        _fail(f"no pude usar la base de datos: {exc}")


def _printable(text: str) -> str:
    """Sin caracteres de control: un mensaje no puede mandarle secuencias a la terminal."""
    return "".join(c for c in text if c.isprintable() or c in "\n\t")


def _title(title: str | None) -> str:
    return _printable(" ".join((title or "").split())) or "(sin título)"


def _when(moment: datetime) -> str:
    return moment.astimezone().strftime("%Y-%m-%d %H:%M")


def _line(row: "SessionRow") -> str:
    s = row.session
    return (
        f"{s.session_id}  {_when(s.updated)}  {s.user_id}  {s.agent_id}  "
        f"no leídos={row.unread}  {_title(s.title)}"
    )


def _to_json(row: "SessionRow") -> dict[str, Any]:
    from inaki.channels.gateway.service import session_to_json

    return {**session_to_json(row.session, row.unread), "usuario_id": row.session.user_id}


def _echo_json(data: object) -> None:
    typer.echo(json.dumps(data, ensure_ascii=False, indent=2))


def _notice(message: str) -> None:
    typer.echo(f"Aviso: {message}", err=True)


def _notice_limit(page: "SessionPage") -> None:
    if len(page.rows) < page.total:
        _notice(f"se muestran {len(page.rows)} de {page.total} sesiones (ver --limit).")


@sessions_app.command("find")
def find(
    text: str = typer.Argument(..., metavar="TEXTO", help="Texto literal a buscar."),
    user: Optional[str] = _USER,
    limit: int = _LIMIT,
    as_json: bool = _JSON,
) -> None:
    """Busca en títulos y mensajes, sin distinguir mayúsculas ni acentos."""
    from inaki.channels.gateway.session_admin import SessionPage

    if not text.strip():
        _fail("el texto a buscar está vacío.")
    admin = _admin(with_history=True)
    page = _run(admin.find(text, user_id=user, limit=limit)) if admin else SessionPage((), 0)
    for agent_id in page.unsearched_agents:
        _notice(f"no pude leer los mensajes del agente '{agent_id}': solo busqué en los títulos.")
    if as_json:
        _echo_json([{**_to_json(r), "fragmento": r.excerpt} for r in page.rows])
    elif not page.rows:
        typer.echo("Sin coincidencias.")
    else:
        for row in page.rows:
            typer.echo(_line(row))
            if row.excerpt is not None:
                typer.echo(f"    {_printable(row.excerpt)}")
    _notice_limit(page)


@sessions_app.command("list")
def list_items(
    unread: bool = typer.Option(False, "--unread", help="Solo las que tienen no leídos."),
    user: Optional[str] = _USER,
    limit: int = _LIMIT,
    as_json: bool = _JSON,
) -> None:
    """Lista las sesiones, de la más reciente a la más vieja."""
    from inaki.channels.gateway.session_admin import SessionPage

    admin = _admin()
    page = (
        _run(admin.list_items(user_id=user, unread_only=unread, limit=limit))
        if admin
        else SessionPage((), 0)
    )
    if as_json:
        _echo_json([_to_json(r) for r in page.rows])
    elif not page.rows:
        typer.echo("No hay sesiones.")
    else:
        for row in page.rows:
            typer.echo(_line(row))
    _notice_limit(page)


@sessions_app.command("mark")
def mark(
    state: ReadState = typer.Argument(..., metavar="read|unread", help="Estado a fijar."),
    ids: list[str] = typer.Argument(..., metavar="ID...", help="Ids o prefijos únicos."),
    as_json: bool = _JSON,
) -> None:
    """Marca sesiones como leídas o no leídas; si un id falla no cambia ninguna."""
    admin = _admin()
    if admin is None:
        _fail("todavía no hay sesiones del gateway.")
    results = _run(admin.mark(ids, unread=state is ReadState.UNREAD))
    if as_json:
        _echo_json(
            [
                {
                    "session_id": r.session.session_id,
                    "titulo": r.session.title,
                    "accion": state.value,
                    "cambiado": r.changed,
                }
                for r in results
            ]
        )
        return
    label = "leída" if state is ReadState.READ else "no leída"
    for r in results:
        prefix = "marcada como" if r.changed else "ya estaba"
        typer.echo(f"{r.session.session_id}  {_title(r.session.title)}: {prefix} {label}.")


@sessions_app.command("show")
def show(
    session_id: str = typer.Argument(..., metavar="ID", help="Id o prefijo único."),
    limit: int = typer.Option(20, "--limit", min=1, help="Máximo de mensajes (los últimos)."),
    as_json: bool = _JSON,
) -> None:
    """Muestra una sesión y sus últimos mensajes. No la marca como leída."""
    from inaki.channels.gateway.messages import message_json

    admin = _admin(with_history=True)
    if admin is None:
        _fail("todavía no hay sesiones del gateway.")
    detail = _run(admin.show(session_id, limit=limit))
    session = detail.row.session
    if detail.messages is None:
        _notice(f"no pude leer los mensajes del agente '{session.agent_id}'.")
    if as_json:
        messages = (
            None if detail.messages is None else [message_json(i, m) for i, m in detail.messages]
        )
        _echo_json({**_to_json(detail.row), "mensajes": messages})
    else:
        typer.echo(_title(session.title))
        typer.echo(f"id: {session.session_id}")
        typer.echo(f"usuario: {session.user_id}")
        typer.echo(f"agente: {session.agent_id}")
        typer.echo(f"tipo: {session.kind}")
        typer.echo(f"creada: {_when(session.created)}")
        typer.echo(f"actualizada: {_when(session.updated)}")
        typer.echo(f"no leídos: {detail.row.unread}")
        for _, message in detail.messages or ():
            stamp = f"{_when(message.timestamp)}  " if message.timestamp else ""
            typer.echo(f"\n{stamp}{message.role.value}:\n{_printable(message.content)}")
    if detail.truncated:
        _notice(f"se muestran los últimos {limit} mensajes (ver --limit).")
