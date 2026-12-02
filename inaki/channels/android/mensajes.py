"""La forma de un mensaje persistido hacia la app: la misma en ``GET .../messages`` y en
el evento ``message.created``, para que el cliente deduplique por ``id``."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from inaki.channels.android.auth import CANAL
from inaki.channels.android.ports import HistorialPaginable
from inaki.shared.message import Message, Role


def mensaje_json(
    id_fila: int | None, mensaje: Message, adjuntos: Sequence[Mapping[str, Any]] | None = None
) -> dict[str, Any]:
    """``id_fila`` es el rowid de ``history.db``; ``None`` si todavía no se conoce.

    ``adjuntos`` (``{file_id, nombre, mime, tamano}``) solo sale si el mensaje trae alguno."""
    salida: dict[str, Any] = {
        "id": id_fila,
        "role": mensaje.role.value,
        "content": mensaje.content,
        "timestamp": mensaje.timestamp.isoformat() if mensaje.timestamp else None,
    }
    if adjuntos:
        salida["adjuntos"] = [dict(a) for a in adjuntos]
    if mensaje.tool_calls:
        salida["tool_calls"] = mensaje.tool_calls
    if mensaje.tool_call_id:
        salida["tool_call_id"] = mensaje.tool_call_id
    return salida


async def buscar_id_reciente(
    historial: HistorialPaginable, agent_id: str, session_id: str, role: Role, contenido: str
) -> int | None:
    """El id de la fila más nueva de la sesión con ese ``role`` y ``contenido``, o ``None``.

    Para anunciar un mensaje que persistió OTRO (el kernel, al cerrar el turno): el evento
    lleva el id de su fila si la encuentra en las últimas filas, y ``None`` si no.
    """
    pagina = await historial.load_page(agent_id, CANAL, session_id, None, 8)
    for id_fila, mensaje in pagina:
        if mensaje.role is role and mensaje.content == contenido:
            return id_fila
    return None
