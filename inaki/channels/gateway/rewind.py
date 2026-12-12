"""Rebobinar una sesión persistente hasta un mensaje del usuario (``rebobinar_desde``).

Va dentro de ``POST /v1/sessions/{id}/messages``: el mensaje elegido y todo lo posterior de
ESA conversación desaparece y después arranca el turno normal con el texto nuevo. Orden:

0. marcar la sesión como "borrándose" (``TurnManager``): mientras dure, un mensaje en vuelo
   se rechaza con ``409 sesion_borrandose`` (el mismo mecanismo que el borrado);
1. si hay un turno vivo, ``409 turno_en_curso`` (no se cancela nada);
2. el id debe ser una fila ``user`` del scope de la sesión, o ``422 rebobinado_invalido``;
3. ``history.db``: filas del scope con ``id >= desde``. El ``agent_state`` NO se toca, y lo ya
   consolidado en memoria a largo plazo se queda (no se puede desaprender);
4. ficheros asociados a esas filas (fila y, si quedan huérfanos, disco);
5. eventos ``message.created`` de la sesión posteriores al último anterior a ``desde``;
6. ``messages.truncated`` durable ``{session_id, desde_id}`` a los dispositivos del usuario.

Con cualquier rechazo (1-2) no se borró nada.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from inaki.channels.gateway.auth import CHANNEL
from inaki.channels.gateway.errors import ErrorApi
from inaki.channels.gateway.files import SqliteFiles
from inaki.channels.gateway.hub import EventHub
from inaki.channels.gateway.ports import ReachableAgent
from inaki.channels.gateway.sessions import Session, SqliteSessions
from inaki.channels.gateway.turns import TurnManager

ERROR_INVALID_REWIND = "rebobinado_invalido"


class RewindService:
    def __init__(
        self,
        *,
        sessions: SqliteSessions,
        files: SqliteFiles,
        hub: EventHub,
        turns: TurnManager,
        agents: Mapping[str, ReachableAgent],
    ) -> None:
        self._sessions = sessions
        self._files = files
        self._hub = hub
        self._turns = turns
        self._agents = agents

    async def rewind(self, session: Session, from_id: int) -> None:
        """Borra ``from_id`` y todo lo posterior de la sesión y publica ``messages.truncated``.

        Raises:
            ErrorApi: ``409 turno_en_curso`` o ``422 rebobinado_invalido``; no se borró nada.
        """
        # La marca va ANTES de mirar el turno y se suelta pase lo que pase: sin ``await``
        # entre marcar y comprobar, ningún turno nuevo se cuela mientras se borra.
        self._turns.mark_being_deleted(session)
        try:
            await self._rewind(session, from_id)
        finally:
            self._turns.release_being_deleted(session)

    async def _rewind(self, session: Session, from_id: int) -> None:
        agent = self._agents[session.agent_id]
        sid = session.session_id
        if self._turns.has_turns(session) or self._turns.working(session.agent_id, sid):
            raise ErrorApi(
                409, "turno_en_curso", "La sesión tiene un turno en curso: esperá a que termine."
            )
        if not await agent.history_store.is_user_message(session.agent_id, CHANNEL, sid, from_id):
            raise ErrorApi(
                422,
                ERROR_INVALID_REWIND,
                "rebobinar_desde debe ser un mensaje del usuario de esta conversación.",
            )
        await agent.history_store.delete_from(session.agent_id, CHANNEL, sid, from_id)
        directory = Path(agent.agent_config.workspace.path).expanduser().resolve() / "gateway"
        await self._files.erase_from_message(session.user_id, sid, from_id, directory)
        await self._sessions.truncate_events(session.user_id, sid, from_id)
        await self._hub.publish(
            session.user_id, "messages.truncated", {"session_id": sid, "desde_id": from_id}, True
        )
