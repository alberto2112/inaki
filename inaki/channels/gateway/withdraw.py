"""Retirar mensajes de la cola de una sesión (``POST /v1/sessions/{id}/messages/withdraw``).

La app edita un mensaje que el agente todavía no leyó: lo retira junto con los que le siguen,
los guarda en el teléfono y los vuelve a enviar al terminar. El servidor no tiene pausas ni
plazos: para él esos mensajes dejan de existir. Orden:

1. ``history.db``: se borran las filas ``encolado`` pedidas, en una transacción que compite con
   el drenaje del turno vivo. Si el PRIMERO ya se leyó, ``409 mensaje_entregado`` y nada cambia;
2. ficheros asociados a esas filas (fila y, si quedan huérfanos, disco);
3. sus eventos ``message.created`` guardados: quien reconecte no debe verlos aparecer;
4. ``messages.withdrawn`` durable ``{session_id, ids, client_message_ids}``.

Un id que ya no está cuenta como retirado: reintentar tras perder la respuesta es seguro.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from inaki.channels.gateway.auth import CHANNEL
from inaki.channels.gateway.errors import ErrorApi
from inaki.channels.gateway.files import SqliteFiles
from inaki.channels.gateway.hub import EventHub
from inaki.channels.gateway.ports import ReachableAgent
from inaki.channels.gateway.service import announce_session
from inaki.channels.gateway.sessions import Session, SqliteSessions

ERROR_MESSAGE_TAKEN = "mensaje_entregado"


class WithdrawService:
    def __init__(
        self,
        *,
        sessions: SqliteSessions,
        files: SqliteFiles,
        hub: EventHub,
        agents: Mapping[str, ReachableAgent],
    ) -> None:
        self._sessions = sessions
        self._files = files
        self._hub = hub
        self._agents = agents

    async def withdraw(self, session: Session, client_message_ids: Sequence[str]) -> list[str]:
        """Retira los mensajes y devuelve, de los pedidos, los que ya no están en la sesión.

        Raises:
            ErrorApi: ``409 mensaje_entregado`` si el agente ya leyó el primero; no se retiró nada.
        """
        # Con el candado de la sesión, un mensaje recién guardado ya se anunció: su
        # ``message.created`` no puede salir después de ``messages.withdrawn``.
        async with self._hub.session_lock(session.session_id):
            return await self._withdraw(session, client_message_ids)

    async def _withdraw(self, session: Session, client_message_ids: Sequence[str]) -> list[str]:
        agent = self._agents[session.agent_id]
        store, uid, sid = agent.history_store, session.user_id, session.session_id
        rows = await store.withdraw_queued(session.agent_id, CHANNEL, sid, client_message_ids)
        if rows is None:
            raise ErrorApi(409, ERROR_MESSAGE_TAKEN, "El agente ya leyó el mensaje.")
        if rows:
            ids = [row_id for row_id, _ in rows]
            directory = Path(agent.agent_config.workspace.path).expanduser().resolve() / "gateway"
            await self._files.erase_messages(uid, sid, ids, directory)
            await self._sessions.delete_message_events(uid, sid, ids)
            await self._hub.publish(
                uid,
                "messages.withdrawn",
                {
                    "session_id": sid,
                    "ids": ids,
                    "client_message_ids": [cmid for _, cmid in rows],
                },
                True,
            )
            await announce_session(self._sessions, self._hub, uid, sid)
        gone = {cmid for _, cmid in rows}
        return [
            cmid
            for cmid in client_message_ids
            if cmid in gone
            or await store.find_client_message(session.agent_id, CHANNEL, sid, cmid) is None
        ]
