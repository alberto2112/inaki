"""La forma de un mensaje persistido hacia la app: la misma en ``GET .../messages`` y en
el evento ``message.created``, para que el cliente deduplique por ``id``."""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Any

from inaki.channels.android.auth import CANAL
from inaki.channels.android.ficheros import Fichero, SqliteFicheros
from inaki.channels.android.ports import HistorialPaginable
from inaki.shared.message import Message, Role


PREFIJO_REFERENCIA = "file:"
"""Cómo nombra la app un fichero dentro de un texto: ``file:<file_id>`` (el id de
``GET /v1/files/{file_id}``). La ruta del servidor nunca sale."""


def referencias_de(ficheros: Iterable[Fichero]) -> dict[str, str]:
    """``ruta → file:<file_id>`` de estos ficheros; si repiten ruta, gana el último."""
    return {f.ruta: f"{PREFIJO_REFERENCIA}{f.file_id}" for f in ficheros}


def reescribir_rutas(texto: str, referencias: Mapping[str, str]) -> str:
    """El BORDE hacia la app: cambia cada ruta de ``referencias`` por su referencia.

    Es la única función que reescribe rutas del servidor en lo que sale al cliente
    (eventos, replay, historial, efímeros): ``history.db`` conserva la ruta real porque el
    agente la necesita. Las rutas más largas se prueban primero, y una ruta solo se reescribe
    entera: si sigue un carácter que la continúa (``/w/a.png.bak``, ``/w/a.png2``) es otra.
    """
    if not texto or not referencias:
        return texto
    alternativas = "|".join(re.escape(r) for r in sorted(referencias, key=len, reverse=True))
    patron = re.compile(rf"(?:{alternativas})(?![\w/-]|\.\w)")
    return patron.sub(lambda m: referencias[m.group(0)], texto)


async def referencias_de_sesion(
    ficheros: SqliteFicheros, usuario_id: str, session_id: str
) -> dict[str, str]:
    """Las referencias de TODOS los ficheros de la sesión (si repiten ruta, el más nuevo)."""
    return referencias_de(await ficheros.listar_por_sesion(usuario_id, session_id))


def mensaje_json(
    id_fila: int | None,
    mensaje: Message,
    adjuntos: Sequence[Mapping[str, Any]] | None = None,
    referencias: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """``id_fila`` es el rowid de ``history.db``; ``None`` si todavía no se conoce.

    ``adjuntos`` (``{file_id, nombre, mime, tamano}``) solo sale si el mensaje trae alguno.
    ``referencias`` (``ruta → file:<id>``) reescribe en el contenido las rutas del servidor."""
    salida: dict[str, Any] = {
        "id": id_fila,
        "role": mensaje.role.value,
        "content": reescribir_rutas(mensaje.content, referencias or {}),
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
    historial: HistorialPaginable,
    agent_id: str,
    session_id: str,
    role: Role,
    contenido: str,
    *,
    limite: int = 8,
    excluir: Collection[int] = (),
) -> int | None:
    """El id de la fila más nueva de la sesión con ese ``role`` y ``contenido``, o ``None``.

    Para anunciar un mensaje que persistió OTRO (el kernel, al cerrar el turno): el evento
    lleva el id de su fila si la encuentra en las últimas ``limite`` filas, y ``None`` si no.
    ``excluir`` salta filas ya reclamadas (dos mensajes de contenido idéntico).
    """
    pagina = await historial.load_page(agent_id, CANAL, session_id, None, limite)
    for id_fila, mensaje in pagina:
        if id_fila in excluir:
            continue
        if mensaje.role is role and mensaje.content == contenido:
            return id_fila
    return None
