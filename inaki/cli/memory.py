"""``inaki memory`` — los recuerdos de todos los agentes, directo contra sus bases (sin daemon)."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Awaitable
from datetime import tzinfo
from typing import TYPE_CHECKING, Any, Optional, TypeVar

import typer

from inaki.cli._common import echo_json, fail, notice, printable, reject_remote

if TYPE_CHECKING:
    from inaki.kernel.domain.memory import MemoryEntry
    from inaki.memory.memory_admin import MemoryAdmin

memory_app = typer.Typer(help="Recuerdos de los agentes: listar, buscar, ver y borrar.")

_T = TypeVar("_T")

_USER = typer.Option(None, "--user", metavar="ID", help="Solo los recuerdos de esa persona.")
_LIMIT = typer.Option(20, "--limit", min=1, help="Máximo de resultados.")
_JSON = typer.Option(False, "--json", help="Salida JSON.")
_ID = typer.Argument(..., metavar="UUID", help="Id completo (ver `inaki memory list`).")


@memory_app.callback()
def _group(ctx: typer.Context) -> None:
    reject_remote(ctx, "memory")


def _open() -> "tuple[MemoryAdmin, tzinfo]":
    from inaki.cli._common import resolve_dirs
    from inaki.config import AgentRegistry, load_global_config
    from inaki.config.tolerance import ConfigIssues
    from inaki.config.boundary import config_boundary
    from inaki.config.home import get_inaki_home
    from inaki.embedding.wiring import EmbeddingProviderFactory
    from inaki.memory.wiring import build_memory_admin
    from inaki.scheduler.domain.cron import resolve_timezone

    config_dir, agents_dir = resolve_dirs()
    with config_boundary(str(get_inaki_home())):
        issues = ConfigIssues(echo=True)
        global_cfg, global_raw = load_global_config(config_dir, issues=issues)
        registry = AgentRegistry(agents_dir, global_raw, issues=issues)
    admin = build_memory_admin(
        registry.list_regular(),
        agent_dir=registry.agent_dir,
        create_embedder=lambda cfg: EmbeddingProviderFactory.create(cfg.embedding, cfg.providers),
    )
    return admin, resolve_timezone(global_cfg.user.timezone)


def _run(coro: Awaitable[_T]) -> _T:
    """Corre la corrutina y convierte los errores esperables en una línea + exit 1."""
    from inaki.shared.errors import InakiError

    try:
        return asyncio.run(coro)  # type: ignore[arg-type]
    except sqlite3.Error as exc:
        fail(f"no pude usar la base de recuerdos: {exc}")
    except (InakiError, ValueError, OSError) as exc:
        fail(str(exc))


def _created(entry: "MemoryEntry", zone: tzinfo) -> str:
    from inaki.memory.memory_admin import utc

    return utc(entry.created_at).astimezone(zone).isoformat()


def _scope(entry: "MemoryEntry") -> str:
    return f"{entry.channel or '-'}/{entry.chat_id or '-'}"


def _to_json(entry: "MemoryEntry", zone: tzinfo) -> dict[str, Any]:
    return {
        "id": entry.id,
        "agent_id": entry.agent_id,
        "channel": entry.channel,
        "chat_id": entry.chat_id,
        "content": entry.content,
        "tags": entry.tags,
        "relevance": entry.relevance,
        "created_at": _created(entry, zone),
    }


def _echo_entry(entry: "MemoryEntry", zone: tzinfo, extra: str = "") -> None:
    day = _created(entry, zone)[:10]
    typer.echo(f"{entry.id}  {day}  {entry.agent_id or '-'}  {_scope(entry)}{extra}")
    typer.echo(f"    {printable(' '.join(entry.content.split()))}")


@memory_app.command("list")
def list_items(
    user: Optional[str] = _USER,
    limit: int = _LIMIT,
    as_json: bool = _JSON,
) -> None:
    """Lista los recuerdos, del más nuevo al más viejo."""
    admin, zone = _open()
    entries = _run(admin.list_items(user=user, limit=limit + 1))
    more, entries = len(entries) > limit, entries[:limit]
    if as_json:
        echo_json([_to_json(e, zone) for e in entries])
    elif not entries:
        typer.echo("No hay recuerdos.")
    else:
        for entry in entries:
            _echo_entry(entry, zone)
    if more:
        notice(f"se muestran los {limit} más nuevos (ver --limit).")


@memory_app.command("search")
def search(
    text: str = typer.Argument(..., metavar="TEXTO", help="Qué buscar, por significado."),
    user: Optional[str] = _USER,
    limit: int = _LIMIT,
    as_json: bool = _JSON,
) -> None:
    """Busca por significado, no por texto literal. Carga el modelo de embeddings."""
    admin, zone = _open()
    found = _run(admin.search(text, user=user, limit=limit))
    if as_json:
        echo_json([{**_to_json(e, zone), "score": round(score, 4)} for e, score in found])
    elif not found:
        typer.echo("No hay recuerdos.")
    else:
        for entry, score in found:
            _echo_entry(entry, zone, f"  similitud={score:.2f}")


@memory_app.command("show")
def show(memory_id: str = _ID) -> None:
    """Muestra un recuerdo completo, también si está borrado."""
    admin, zone = _open()
    entry = _run(admin.get(memory_id))
    if entry is None:
        fail(f"no existe el recuerdo '{memory_id}'.")
    typer.echo(f"id: {entry.id}")
    typer.echo(f"agente: {entry.agent_id or '-'}")
    typer.echo(f"de: {_scope(entry)}")
    typer.echo(f"creado: {_created(entry, zone)[:16].replace('T', ' ')}")
    typer.echo(f"relevancia: {entry.relevance:.2f}")
    typer.echo(f"etiquetas: {printable(', '.join(entry.tags)) or '-'}")
    typer.echo(f"estado: {'borrado' if entry.deleted else 'activo'}")
    typer.echo(f"\n{printable(entry.content)}")


@memory_app.command("delete")
def delete(
    memory_id: str = _ID,
    yes: bool = typer.Option(False, "--yes", "-y", help="No pedir confirmación."),
) -> None:
    """Borra un recuerdo y lo saca del resumen que lee el agente."""
    admin, zone = _open()
    entry = _run(admin.get(memory_id))
    if entry is None:
        fail(f"no existe el recuerdo '{memory_id}'.")
    if not yes and not entry.deleted:
        _echo_entry(entry, zone)
        typer.confirm("¿Borrar este recuerdo?", abort=True)
    result = _run(admin.delete(memory_id))
    if result is None:
        fail(f"no existe el recuerdo '{memory_id}'.")
    state = "ya estaba borrado" if result.already_deleted else "borrado"
    typer.echo(f"{memory_id}: {state}.")
    if not result.digest_updated:
        fail(
            "no pude regenerar el digest: el agente todavía lo lee en su resumen. "
            "Corregí el problema y repetí el comando."
        )
