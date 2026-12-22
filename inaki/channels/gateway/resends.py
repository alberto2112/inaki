"""Reconocer un mensaje que la app envía dos veces (``client_message_id``).

La app no puede distinguir "no llegó" de "llegó y se perdió la respuesta", así que ante la duda
reenvía con el mismo id. Acá se decide ANTES de tocar nada (rebobinar, guardar ficheros,
transcribir): si la fila ya está en ``history.db``, el reenvío no hace nada más.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager

from inaki.channels.gateway.auth import CHANNEL
from inaki.channels.gateway.ports import ReachableAgent
from inaki.channels.gateway.sessions import Session

_Key = tuple[str, str, str]


class ResendGuard:
    def __init__(self, agents: Mapping[str, ReachableAgent]) -> None:
        self._agents = agents
        self._locks: dict[_Key, asyncio.Lock] = {}
        # clave -> peticiones que la usan: la última se lleva el candado.
        self._users: dict[_Key, int] = {}

    @asynccontextmanager
    async def claim(
        self, session: Session, client_message_id: str | None
    ) -> AsyncIterator[int | None]:
        """Entrega el id de fila del mensaje si ya se guardó, o ``None`` si es nuevo.

        Mientras dura el bloque, otra petición con el mismo id espera: dos envíos simultáneos
        no pasan los dos por nuevos. Si el primero falla sin guardar nada, el segundo sigue.
        """
        if client_message_id is None:
            yield None
            return
        key = (session.agent_id, session.session_id, client_message_id)
        lock = self._locks.setdefault(key, asyncio.Lock())
        self._users[key] = self._users.get(key, 0) + 1
        try:
            async with lock:
                store = self._agents[session.agent_id].history_store
                yield await store.find_client_message(
                    session.agent_id, CHANNEL, session.session_id, client_message_id
                )
        finally:
            self._users[key] -= 1
            if not self._users[key]:
                del self._users[key]
                del self._locks[key]
