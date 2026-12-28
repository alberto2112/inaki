"""La forma de un mensaje persistido hacia la app: la misma en ``GET .../messages`` y en
el evento ``message.created``, para que el cliente deduplique por ``id``."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from inaki.channels.gateway.auth import CHANNEL
from inaki.channels.gateway.files import File, SqliteFiles
from inaki.channels.gateway.hub import EventHub
from inaki.channels.gateway.ports import PaginableHistory
from inaki.shared.message import Message, Role


REFERENCE_PREFIX = "file:"
"""Cómo nombra la app un fichero dentro de un texto: ``file:<file_id>`` (el id de
``GET /v1/files/{file_id}``). La ruta del servidor nunca sale."""


def references_of(files: Iterable[File]) -> dict[str, str]:
    """``ruta → file:<file_id>`` de estos ficheros; si repiten ruta, gana el último."""
    return {f.path: f"{REFERENCE_PREFIX}{f.file_id}" for f in files}


def rewrite_paths(text: str, references: Mapping[str, str]) -> str:
    """El BORDE hacia la app: cambia cada ruta de ``referencias`` por su referencia.

    Es la única función que reescribe rutas del servidor en lo que sale al cliente
    (eventos, replay, historial, efímeros): ``history.db`` conserva la ruta real porque el
    agente la necesita. Las rutas más largas se prueban primero, y una ruta solo se reescribe
    entera: si sigue un carácter que la continúa (``/w/a.png.bak``, ``/w/a.png2``) es otra.
    """
    if not text or not references:
        return text
    alternatives = "|".join(re.escape(r) for r in sorted(references, key=len, reverse=True))
    pattern = re.compile(rf"(?:{alternatives})(?![\w/-]|\.\w)")
    return pattern.sub(lambda m: references[m.group(0)], text)


async def session_references(files: SqliteFiles, user_id: str, session_id: str) -> dict[str, str]:
    """Las referencias de TODOS los ficheros de la sesión (si repiten ruta, el más nuevo)."""
    return references_of(await files.list_by_session(user_id, session_id))


def message_json(
    row_id: int | None,
    message: Message,
    attachments: Sequence[Mapping[str, Any]] | None = None,
    references: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """``row_id`` es el rowid de ``history.db``; ``None`` si todavía no se conoce.

    ``adjuntos`` (``{file_id, nombre, mime, tamano}``) solo sale si el mensaje trae alguno, y
    ``client_message_id`` solo si el cliente le puso uno al enviarlo. ``tool_ok`` (si la tool
    terminó bien) solo sale en un mensaje ``tool`` del que se sabe. ``entrega`` (``encolado`` o
    ``depositado``) solo sale en un mensaje del usuario que el agente todavía no leyó.
    ``referencias`` (``ruta → file:<id>``) reescribe en el contenido las rutas del servidor."""
    output: dict[str, Any] = {
        "id": row_id,
        "role": message.role.value,
        "content": rewrite_paths(message.content, references or {}),
        "timestamp": message.timestamp.isoformat() if message.timestamp else None,
    }
    if attachments:
        output["adjuntos"] = [dict(a) for a in attachments]
    if message.client_message_id:
        output["client_message_id"] = message.client_message_id
    if message.delivery is not None:
        output["entrega"] = message.delivery.value
    if message.tool_calls:
        output["tool_calls"] = message.tool_calls
    if message.tool_call_id:
        output["tool_call_id"] = message.tool_call_id
    if message.tool_ok is not None:
        output["tool_ok"] = message.tool_ok
    return output


async def announce_taken(
    hub: EventHub, user_id: str, session_id: str, messages: Sequence[Message]
) -> None:
    """``messages.taken`` durable: el agente acaba de leer estos mensajes que esperaban."""
    async with hub.session_lock(session_id):
        await hub.publish(
            user_id,
            "messages.taken",
            {
                "session_id": session_id,
                "ids": [m.row_id for m in messages],
                "client_message_ids": [
                    m.client_message_id for m in messages if m.client_message_id
                ],
            },
            True,
        )


async def find_recent_id(
    history: PaginableHistory,
    agent_id: str,
    session_id: str,
    role: Role,
    content: str,
    *,
    limit: int = 8,
) -> int | None:
    """El id de la fila más nueva de la sesión con ese ``role`` y ``contenido``, o ``None``.

    Para anunciar un mensaje que persistió OTRO (el kernel, al cerrar el turno): el evento
    lleva el id de su fila si la encuentra en las últimas ``limite`` filas, y ``None`` si no.
    """
    page = await history.load_page(agent_id, CHANNEL, session_id, None, limit)
    for row_id, message in page:
        if message.role is role and message.content == content:
            return row_id
    return None
