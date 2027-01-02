"""``inaki sessions`` — las sesiones del gateway, directo contra ``gateway.db`` (sin daemon).

``instructions`` alcanza además a las conversaciones de los otros canales (``telegram:<chat>``).

Los mensajes salen del ``history.db`` de cada agente. Crear y marcar dejan guardado su
evento, pero este proceso no puede repartirlo: una app conectada no se entera al
instante (ver ``docs/canal-gateway.md``).
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Awaitable
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional, TypeVar

import typer

from inaki.cli._common import (
    echo_json,
    fail,
    local_minute,
    notice,
    printable,
    reject_remote,
)

if TYPE_CHECKING:
    from inaki.channels.gateway.session_admin import SessionAdmin, SessionPage, SessionRow

sessions_app = typer.Typer(
    help="Sesiones del gateway: crear, buscar, listar, mostrar, marcar e instrucciones."
)

_T = TypeVar("_T")


class ReadState(str, Enum):
    READ = "read"
    UNREAD = "unread"


_USER = typer.Option(None, "--user", metavar="ID", help="Solo las sesiones de ese usuario.")
_LIMIT = typer.Option(20, "--limit", min=1, help="Máximo de resultados.")
_JSON = typer.Option(False, "--json", help="Salida JSON.")


@sessions_app.callback()
def _group(ctx: typer.Context) -> None:
    reject_remote(ctx, "sessions")


def _admin(*, with_history: bool = False, for_writing: bool = False) -> "SessionAdmin | None":
    """La vista de operador del home de instancia, o ``None`` si aún no hay ``gateway.db``.

    Los ficheros que faltan no se crean (consultar no puede inventar una base vacía), salvo
    ``for_writing``: un agente que aún no conversó estrena ahí su historial.
    """
    from inaki.channels.gateway.config import GatewayListenerConfig
    from inaki.channels.gateway.wiring import build_session_admin
    from inaki.cli._common import resolve_dirs
    from inaki.config import AgentRegistry, load_global_config
    from inaki.config.tolerance import ConfigIssues
    from inaki.config.boundary import config_boundary
    from inaki.config.home import get_inaki_home
    from inaki.memory.wiring import build_history_store

    config_dir, agents_dir = resolve_dirs()
    with config_boundary(str(get_inaki_home())):
        issues = ConfigIssues(echo=True)
        global_cfg, global_raw = load_global_config(config_dir, issues=issues)
        listener = global_cfg.listener("gateway", GatewayListenerConfig) or GatewayListenerConfig()
        agents = (
            AgentRegistry(agents_dir, global_raw, issues=issues).list_all() if with_history else []
        )
    if not Path(listener.db_filename).is_file():
        return None
    histories = {
        cfg.id: build_history_store(cfg)
        for cfg in agents
        if for_writing or Path(cfg.chat_history.db_filename).is_file()
    }
    return build_session_admin(
        listener.db_filename, histories, retention_hours=listener.event_retention_hours
    )


def _run(coro: Awaitable[_T]) -> _T:
    """Corre la corrutina y convierte los errores esperables en una línea + exit 1."""
    from inaki.channels.gateway.session_admin import AmbiguousSessionError, UnknownSessionError
    from inaki.shared.errors import IdentityError

    try:
        return asyncio.run(coro)  # type: ignore[arg-type]
    except AmbiguousSessionError as exc:
        lines = [f"  {s.session_id}  {_title(s.title)}" for s in exc.candidates]
        fail("\n".join([str(exc), *lines]))
    except (UnknownSessionError, IdentityError, ValueError) as exc:
        fail(str(exc))
    except (sqlite3.Error, OSError) as exc:
        fail(f"no pude usar la base de datos: {exc}")


def _title(title: str | None) -> str:
    return printable(" ".join((title or "").split())) or "(sin título)"


def _line(row: "SessionRow") -> str:
    s = row.session
    return (
        f"{s.session_id}  {local_minute(s.updated)}  {s.user_id}  {s.agent_id}  "
        f"no leídos={row.unread}  {_title(s.title)}"
    )


def _to_json(row: "SessionRow") -> dict[str, Any]:
    from inaki.channels.gateway.service import session_to_json

    return {**session_to_json(row.session, row.unread), "usuario_id": row.session.user_id}


def _notice_limit(page: "SessionPage") -> None:
    if len(page.rows) < page.total:
        notice(f"se muestran {len(page.rows)} de {page.total} sesiones (ver --limit).")


@sessions_app.command("create")
def create(
    user: Optional[str] = typer.Option(
        None, "--user", metavar="ID", help="Dueño de la sesión (default: channels.cli.user)."
    ),
    agent: Optional[str] = typer.Option(
        None, "--agent", "-a", metavar="ID", help="Agente (default: app.default_agent)."
    ),
    title: Optional[str] = typer.Option(
        None, "--title", metavar="TEXTO", help="Título (default: automático en el primer turno)."
    ),
    as_json: bool = _JSON,
) -> None:
    """Crea una sesión vacía. Una app abierta la ve cuando vuelve a pedir la lista."""
    admin = _admin()
    if admin is None:
        fail("todavía no hay gateway.db: la crea el daemon al arrancar con el canal gateway.")
    user_id, agent_id = _owner_and_agent(user, agent)
    row = _run(admin.create(user_id, agent_id, title))
    if as_json:
        echo_json(_to_json(row))
        return
    s = row.session
    typer.echo(f"Sesión creada: {s.session_id}  {s.user_id}  {s.agent_id}  {_title(s.title)}")


def _owner_and_agent(user: str | None, agent: str | None) -> tuple[str, str]:
    """El usuario y el agente de una sesión nueva, con los defaults de la config.

    Exige lo mismo que la API: una sesión de un agente que el gateway no atiende, o que el
    usuario no tiene permitido, nunca se vería en la app.
    """
    from inaki.channels.cli.config import CliChannelConfig
    from inaki.cli._common import resolve_dirs
    from inaki.config import AgentRegistry, load_global_config
    from inaki.config.tolerance import ConfigIssues
    from inaki.config.boundary import config_boundary
    from inaki.config.home import get_inaki_home
    from inaki.identity.wiring import build_identity_cli

    config_dir, agents_dir = resolve_dirs()
    with config_boundary(str(get_inaki_home())):
        issues = ConfigIssues(echo=True)
        global_cfg, global_raw = load_global_config(config_dir, issues=issues)
        agents = {
            cfg.id: cfg
            for cfg in AgentRegistry(agents_dir, global_raw, issues=issues).list_regular()
        }

    agent_id = agent or global_cfg.app.default_agent
    if agent_id not in agents:
        fail(f"no existe el agente '{agent_id}'.")
    cfg = agents[agent_id]
    if not cfg.is_channel_active("gateway"):
        fail(
            f"el agente '{agent_id}' no atiende el gateway (falta channels.gateway.enabled: true)."
        )

    if user is None:
        cli = cfg.channel("cli", CliChannelConfig)
        user = cli.user if cli else None
    if not user:
        fail("falta el usuario: pasá --user o configurá channels.cli.user.")
    owner = _run(build_identity_cli(global_cfg.identity).show(user))
    if owner.revoked_at is not None:
        fail(f"el usuario '{owner.id}' está revocado.")
    if owner.agents is not None and agent_id not in owner.agents:
        fail(f"el usuario '{owner.id}' no tiene permitido el agente '{agent_id}'.")
    return owner.id, agent_id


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
        fail("el texto a buscar está vacío.")
    admin = _admin(with_history=True)
    page = _run(admin.find(text, user_id=user, limit=limit)) if admin else SessionPage((), 0)
    for agent_id in page.unsearched_agents:
        notice(f"no pude leer los mensajes del agente '{agent_id}': solo busqué en los títulos.")
    if as_json:
        echo_json([{**_to_json(r), "fragmento": r.excerpt} for r in page.rows])
    elif not page.rows:
        typer.echo("Sin coincidencias.")
    else:
        for row in page.rows:
            typer.echo(_line(row))
            if row.excerpt is not None:
                typer.echo(f"    {printable(row.excerpt)}")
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
        echo_json([_to_json(r) for r in page.rows])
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
        fail("todavía no hay sesiones del gateway.")
    results = _run(admin.mark(ids, unread=state is ReadState.UNREAD))
    if as_json:
        echo_json(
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
        fail("todavía no hay sesiones del gateway.")
    detail = _run(admin.show(session_id, limit=limit))
    session = detail.row.session
    if detail.messages is None:
        notice(f"no pude leer los mensajes del agente '{session.agent_id}'.")
    if as_json:
        messages = (
            None if detail.messages is None else [message_json(i, m) for i, m in detail.messages]
        )
        echo_json({**_to_json(detail.row), "mensajes": messages})
    else:
        typer.echo(_title(session.title))
        typer.echo(f"id: {session.session_id}")
        typer.echo(f"usuario: {session.user_id}")
        typer.echo(f"agente: {session.agent_id}")
        typer.echo(f"tipo: {session.kind}")
        typer.echo(f"creada: {local_minute(session.created)}")
        typer.echo(f"actualizada: {local_minute(session.updated)}")
        typer.echo(f"no leídos: {detail.row.unread}")
        for _, message in detail.messages or ():
            stamp = f"{local_minute(message.timestamp)}  " if message.timestamp else ""
            typer.echo(f"\n{stamp}{message.role.value}:\n{printable(message.content)}")
    if detail.truncated:
        notice(f"se muestran los últimos {limit} mensajes (ver --limit).")


@sessions_app.command("instructions")
def instructions(
    ref: str = typer.Argument(
        ..., metavar="SESION", help="Id o prefijo de una sesión del gateway, o CANAL:CHAT_ID."
    ),
    agent: Optional[str] = typer.Option(
        None, "--agent", "-a", metavar="ID", help="Agente de la conversación CANAL:CHAT_ID."
    ),
    new_text: Optional[str] = typer.Option(
        None, "--set", metavar="TEXTO", help="Reemplaza las instrucciones."
    ),
    file: Optional[typer.FileText] = typer.Option(
        None, "--file", metavar="RUTA", help="Las reemplaza con el fichero ('-' lee la entrada)."
    ),
    clear: bool = typer.Option(False, "--clear", help="Las borra."),
    as_json: bool = _JSON,
) -> None:
    """Muestra o cambia las instrucciones propias de una conversación.

    Valen desde el turno siguiente, sin reiniciar el daemon. Ej: `instructions
    telegram:-100123 --set "Respondé en inglés"`.
    """
    if sum((new_text is not None, file is not None, clear)) > 1:
        fail("--set, --file y --clear se excluyen: usá uno.")
    if file is not None:
        try:
            new_text = file.read()
        except UnicodeDecodeError:
            fail("el fichero no es texto UTF-8.")
    if new_text is not None and not new_text.strip():
        fail("el texto está vacío: para borrar las instrucciones usá --clear.")
    change = "" if clear else new_text

    channel, separator, chat_id = ref.strip().partition(":")
    if not separator or channel == "gateway":
        if agent is not None:
            fail("--agent solo vale con CANAL:CHAT_ID: una sesión del gateway ya tiene agente.")
        agent_id, channel, chat_id, text = _session_instructions(
            chat_id if separator else channel, change
        )
    else:
        agent_id, text = _chat_instructions(channel, chat_id, agent, change)

    if as_json:
        echo_json(
            {"agent_id": agent_id, "channel": channel, "chat_id": chat_id, "instrucciones": text}
        )
        return
    where = f"{channel}:{chat_id} (agente {agent_id})"
    if change:
        typer.echo(f"Instrucciones guardadas en {where}.")
    elif clear:
        typer.echo(f"Instrucciones borradas en {where}.")
    else:
        typer.echo(printable(text) or "(sin instrucciones)")


def _session_instructions(prefix: str, change: str | None) -> tuple[str, str, str, str]:
    admin = _admin(with_history=True, for_writing=change is not None)
    if admin is None:
        fail("todavía no hay sesiones del gateway.")
    session, text = _run(
        admin.instructions(prefix) if change is None else admin.set_instructions(prefix, change)
    )
    return session.agent_id, "gateway", session.session_id, text


def _chat_instructions(
    channel: str, chat_id: str, agent_id: str | None, change: str | None
) -> tuple[str, str]:
    from inaki.cli._common import resolve_dirs
    from inaki.config import AgentRegistry, load_global_config
    from inaki.config.tolerance import ConfigIssues
    from inaki.config.boundary import config_boundary
    from inaki.config.channels import registered_channels
    from inaki.config.home import get_inaki_home
    from inaki.memory.adapters.sqlite_history_reader import (
        HistoryFilter,
        HistoryReadError,
        SqliteHistoryReader,
    )
    from inaki.memory.wiring import build_history_store
    from inaki.shared.identity import IdentityScope

    config_dir, agents_dir = resolve_dirs()
    with config_boundary(str(get_inaki_home())):
        issues = ConfigIssues(echo=True)
        _, global_raw = load_global_config(config_dir, issues=issues)
        agents = {
            cfg.id: cfg for cfg in AgentRegistry(agents_dir, global_raw, issues=issues).list_all()
        }
    # Los que conversan declaran ``enabled``; ``cli`` solo configura y su chat no tiene id.
    channels = [n for n, c in registered_channels().items() if "enabled" in c.model.model_fields]
    if channel not in channels:
        fail(f"no existe el canal '{channel}': usá uno de {', '.join(channels)}.")
    if not chat_id:
        fail(f"falta el chat: {channel}:CHAT_ID.")
    if agent_id is not None and agent_id not in agents:
        fail(f"no existe el agente '{agent_id}'.")

    reader = SqliteHistoryReader([cfg.chat_history.db_filename for cfg in agents.values()])
    try:
        found = reader.conversations(HistoryFilter(agent_id, channel, chat_id))
    except HistoryReadError as exc:
        fail(str(exc))
    if agent_id is None:
        candidates = [a for a, _ in found if a in agents]
        if not candidates:
            fail(f"no hay mensajes de {channel}:{chat_id}: indicá el agente con --agent.")
        if len(candidates) > 1:
            fail(f"{channel}:{chat_id} habla con {', '.join(candidates)}: elegí con --agent.")
        [agent_id] = candidates
    elif not found:
        notice(f"'{agent_id}' no tiene mensajes de {channel}:{chat_id}; revisá el chat.")

    cfg = agents[agent_id]
    if change is None and not Path(cfg.chat_history.db_filename).is_file():
        return agent_id, ""
    store = build_history_store(cfg)
    scope = IdentityScope(channel, chat_id)
    if change is not None:
        _run(store.save_instructions(agent_id, scope, change))
    return agent_id, _run(store.load_instructions(agent_id, scope))
