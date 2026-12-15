"""Rellena ``ficheros.origen`` de las filas anteriores a la columna, desde el historial.

Una fila vieja sabe a qué mensaje de ``history.db`` pertenece (``mensaje_id``): si ese mensaje
lo escribió la persona (``role=user`` sin ``origin``) el fichero lo subió ella (``usuario``); si
es del asistente, lo envió el agente (``agente``). Todo lo demás se queda en ``NULL``
(desconocido), que es honesto: un ``user`` con ``origin`` (prompt del scheduler, ``[bg-N]``), un
rol de rastro (``tool``), un mensaje que ya no existe, una fila sin sesión o sin mensaje, o un
agente que ya no está.

Es idempotente (solo toca filas con ``origen`` NULL y nunca pisa uno conocido) y corre en cada
arranque del canal: lo que no se pudo resolver hoy se reintenta, y el costo de lo que nunca se
resolverá es una consulta por (agente, sesión).
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Mapping

from inaki.channels.gateway.auth import CHANNEL
from inaki.channels.gateway.files import ORIGIN_AGENT, ORIGIN_USER, SqliteFiles
from inaki.channels.gateway.ports import ReachableAgent
from inaki.shared.message import Role

logger = logging.getLogger(__name__)


def _origin_of(role: Role, origin: str | None) -> str | None:
    if role is Role.USER and origin is None:
        return ORIGIN_USER
    if role is Role.ASSISTANT:
        return ORIGIN_AGENT
    return None


async def backfill_origin(files: SqliteFiles, agents: Mapping[str, ReachableAgent]) -> int:
    """Rellena ``origen`` donde el historial lo permite; devuelve cuántas filas actualizó.

    Un fallo de lectura del historial de un agente se loguea (nombrando la capacidad que queda
    sin rellenar) y no impide el arranque ni los demás agentes. Lo mismo con ``gateway.db``
    (bloqueada, por ejemplo): leer o escribir ``origen`` es best-effort y se reintenta en el
    próximo arranque; el canal arranca igual.
    """
    try:
        pending = await files.unresolved_origins()
    except Exception as exc:  # noqa: BLE001 — el relleno es best-effort, el arranque no
        logger.error(
            "Gateway: no se pudo rellenar el origen de los ficheros (lectura de gateway.db: %s)",
            type(exc).__name__,
        )
        return 0
    by_scope: dict[tuple[str, str], list[tuple[str, int]]] = defaultdict(list)
    for file_id, agent_id, session_id, message_id in pending:
        if agent_id in agents:
            by_scope[(agent_id, session_id)].append((file_id, message_id))
    updated = 0
    for (agent_id, session_id), rows in by_scope.items():
        history = agents[agent_id].history_store
        try:
            roles = await history.message_roles(
                agent_id, CHANNEL, session_id, sorted({m for _, m in rows})
            )
        except Exception as exc:  # noqa: BLE001 — un historial roto no debe frenar el arranque
            logger.error(
                "Gateway: no se pudo rellenar el origen de los ficheros del agente %s (%s)",
                agent_id,
                type(exc).__name__,
            )
            continue
        by_origin: dict[str, list[str]] = defaultdict(list)
        for file_id, message_id in rows:
            resolved = roles.get(message_id)
            origin = _origin_of(*resolved) if resolved is not None else None
            if origin is not None:
                by_origin[origin].append(file_id)
        for origin, ids in by_origin.items():
            try:
                updated += await files.set_origin(ids, origin)
            except Exception as exc:  # noqa: BLE001 — el relleno es best-effort, el arranque no
                logger.error(
                    "Gateway: no se pudo rellenar el origen de los ficheros del agente %s "
                    "(escritura de gateway.db: %s)",
                    agent_id,
                    type(exc).__name__,
                )
    if updated:
        logger.info("Gateway: origen rellenado en %d ficheros anteriores a la columna", updated)
    return updated
