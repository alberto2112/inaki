"""``inaki history`` — buscar, mirar y exportar conversaciones guardadas, en solo lectura.

Lee la base de cada agente (``chat_history.db_filename``) con o sin el daemon corriendo.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, tzinfo
from enum import Enum
from typing import TYPE_CHECKING, Any, Optional

import typer

from inaki.cli._common import echo_json, fail, notice, printable, reject_remote

if TYPE_CHECKING:
    from inaki.memory.adapters.sqlite_history_reader import HistoryEntry, SqliteHistoryReader

history_app = typer.Typer(help="Historial de conversaciones: buscar, ver lo último y exportar.")


class SpeakerRole(str, Enum):
    USER = "user"
    ASSISTANT = "assistant"


class ExportFormat(str, Enum):
    MD = "md"
    JSON = "json"


_AGENT = typer.Option(None, "--agent", "-a", metavar="ID", help="Solo las de ese agente.")
_CHANNEL = typer.Option(None, "--channel", metavar="CANAL", help="Solo las de ese canal.")
_CHAT_ID = typer.Option(None, "--chat-id", metavar="ID", help="Solo ese chat.")
_LIMIT = typer.Option(20, "--limit", min=1, help="Máximo de mensajes.")

_PRUNED = (
    "la consolidación de memoria borra mensajes viejos: que algo no aparezca no prueba que "
    "no haya pasado."
)


@history_app.callback()
def _group(ctx: typer.Context) -> None:
    reject_remote(ctx, "history")


def _open() -> "tuple[SqliteHistoryReader, tzinfo]":
    """El lector sobre las bases de todos los agentes, y la zona horaria del usuario."""
    from inaki.cli._common import resolve_dirs
    from inaki.config import AgentRegistry, load_global_config
    from inaki.config.tolerance import ConfigIssues
    from inaki.config.boundary import config_boundary
    from inaki.config.home import get_inaki_home
    from inaki.memory.adapters.sqlite_history_reader import SqliteHistoryReader
    from inaki.scheduler.domain.cron import resolve_timezone

    config_dir, agents_dir = resolve_dirs()
    with config_boundary(str(get_inaki_home())):
        issues = ConfigIssues(echo=True)
        global_cfg, global_raw = load_global_config(config_dir, issues=issues)
        agents = AgentRegistry(agents_dir, global_raw, issues=issues).list_all()
    # La base global va aunque ningún agente la use hoy: puede guardar los de antes.
    paths = [global_cfg.chat_history.db_filename, *(a.chat_history.db_filename for a in agents)]
    return SqliteHistoryReader(paths), resolve_timezone(global_cfg.user.timezone)


def _minute(moment: datetime, zone: tzinfo) -> str:
    return moment.astimezone(zone).strftime("%Y-%m-%d %H:%M")


def _speaker(entry: "HistoryEntry") -> str:
    return f"{entry.role} ({entry.origin})" if entry.origin else entry.role


def _heading(entry: "HistoryEntry", zone: tzinfo) -> str:
    chat = f"{entry.channel}/{entry.chat_id}"
    return f"{_minute(entry.timestamp, zone)}  {entry.agent_id}  {chat}  {_speaker(entry)}"


def _to_json(entry: "HistoryEntry", zone: tzinfo) -> dict[str, Any]:
    return {
        "id": entry.row_id,
        "agent_id": entry.agent_id,
        "channel": entry.channel,
        "chat_id": entry.chat_id,
        "role": entry.role,
        "origin": entry.origin,
        "timestamp": entry.timestamp.astimezone(zone).isoformat(),
        "content": entry.content,
    }


@history_app.command("search")
def search(
    text: str = typer.Argument(..., metavar="TEXTO", help="Texto literal a buscar."),
    chat_id: Optional[str] = _CHAT_ID,
    role: Optional[SpeakerRole] = typer.Option(None, "--role", help="Quién lo dijo."),
    agent: Optional[str] = _AGENT,
    channel: Optional[str] = _CHANNEL,
    limit: int = _LIMIT,
    as_json: bool = typer.Option(False, "--json", help="Salida JSON."),
) -> None:
    """Busca en los mensajes, sin distinguir mayúsculas ni acentos. Primero lo más nuevo."""
    from inaki.memory.adapters.sqlite_history_reader import HistoryFilter, HistoryReadError
    from inaki.shared.message import Role

    reader, zone = _open()
    where = HistoryFilter(agent, channel, chat_id, Role(role.value) if role else None)
    try:
        matches, more = reader.search(text, where, limit=limit)
    except (HistoryReadError, ValueError) as exc:
        fail(str(exc))
    if as_json:
        echo_json([{**_to_json(m.entry, zone), "fragmento": m.excerpt} for m in matches])
    elif not matches:
        typer.echo("Sin coincidencias.")
    else:
        for match in matches:
            typer.echo(_heading(match.entry, zone))
            typer.echo(f"    {printable(match.excerpt)}")
    if not matches:
        notice(_PRUNED)
    if more:
        notice(f"se muestran las {limit} coincidencias más nuevas (ver --limit).")


@history_app.command("last")
def last(
    chat_id: Optional[str] = _CHAT_ID,
    agent: Optional[str] = _AGENT,
    channel: Optional[str] = _CHANNEL,
    limit: int = _LIMIT,
) -> None:
    """Muestra los últimos mensajes, en orden cronológico."""
    from inaki.memory.adapters.sqlite_history_reader import HistoryFilter, HistoryReadError

    reader, zone = _open()
    try:
        entries = reader.last(HistoryFilter(agent, channel, chat_id), limit=limit)
    except HistoryReadError as exc:
        fail(str(exc))
    if not entries:
        typer.echo("No hay mensajes.")
        notice(_PRUNED)
    for i, entry in enumerate(entries):
        separator = "\n" if i else ""
        typer.echo(f"{separator}{_heading(entry, zone)}\n{printable(entry.content)}")


# ``ignore_unknown_options``: los grupos de Telegram tienen id negativo, y sin esto
# ``export -100158…`` se leería como un flag.
@history_app.command("export", context_settings={"ignore_unknown_options": True})
def export(
    chat_id: str = typer.Argument(..., metavar="CHAT_ID", help="Chat a exportar."),
    output_format: ExportFormat = typer.Option(ExportFormat.MD, "--format", help="Formato."),
    since: Optional[str] = typer.Option(
        None, "--desde", metavar="FECHA", help="AAAA-MM-DD o ISO con hora, en tu zona horaria."
    ),
    until: Optional[str] = typer.Option(
        None, "--hasta", metavar="FECHA", help="Igual; una fecha sin hora incluye ese día entero."
    ),
    agent: Optional[str] = _AGENT,
    channel: Optional[str] = _CHANNEL,
) -> None:
    """Escribe una conversación en la salida estándar. Ej: `export 123 > chat.md`."""
    from inaki.memory.adapters.sqlite_history_reader import HistoryFilter, HistoryReadError

    reader, zone = _open()
    start = _parse_date(since, zone, end_of_day=False) if since else None
    end = _parse_date(until, zone, end_of_day=True) if until else None
    try:
        found = reader.conversations(HistoryFilter(agent, channel, chat_id))
        if not found:
            fail(f"no hay mensajes guardados del chat '{chat_id}'. Ojo: {_PRUNED}")
        if len(found) > 1:
            options = [f"  --agent {a} --channel {c or repr('')}" for a, c in found]
            fail(
                "\n".join([f"el chat '{chat_id}' está en varias conversaciones; elegí:", *options])
            )
        [(agent_id, channel_name)] = found
        entries = reader.export(
            HistoryFilter(agent_id, channel_name, chat_id), since=start, until=end
        )
    except HistoryReadError as exc:
        fail(str(exc))
    if output_format is ExportFormat.JSON:
        echo_json([_to_json(e, zone) for e in entries])
    else:
        typer.echo(f"# {channel_name}/{chat_id}\n\nAgente: {agent_id}. Mensajes: {len(entries)}.")
        for entry in entries:
            typer.echo(f"\n## {_minute(entry.timestamp, zone)} · {_speaker(entry)}\n")
            typer.echo(printable(entry.content))
    if not entries:
        notice("no hay mensajes en ese rango de fechas.")


def _parse_date(text: str, zone: tzinfo, *, end_of_day: bool) -> datetime:
    try:
        moment = datetime.fromisoformat(text)
        day = date.fromisoformat(text) if len(text) == len("2026-01-31") else None
    except ValueError:
        fail(f"fecha inválida '{text}': usá AAAA-MM-DD o AAAA-MM-DDTHH:MM.")
    if day is None:
        return moment if moment.tzinfo else moment.replace(tzinfo=zone)
    if end_of_day:
        tomorrow = datetime.combine(day + timedelta(days=1), time.min, zone)
        return tomorrow - timedelta(microseconds=1)
    return datetime.combine(day, time.min, zone)
