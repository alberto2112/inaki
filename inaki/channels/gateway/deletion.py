"""Borrar una sesión persistente: el contexto desaparece de la base de datos (S2).

``DELETE /v1/sessions/{id}?consolidar=si|no``. Sin ``consolidar`` y con datos sin consolidar
no se borra nada: ``409 sin_consolidar`` con ``pendientes`` (la app pregunta "Aprender y
borrar · Borrar sin aprender · Cancelar"). Orden del borrado, que borra TODO lo que la sesión
posee y nada más:

0. marcar la sesión como "borrándose" (``TurnManager``): mientras dure, un mensaje en vuelo
   se rechaza con ``409 sesion_borrandose``, y uno que llegue tras el borrado, con 404;
1. cancelar el turno vivo y esperar a que termine (con tope: ``409 turno_en_curso``, nunca
   un borrado a medias) — ANTES de consolidar, para que vea las filas finales. Sin
   ``consolidar``, si había turno se vuelve a medir ``pendientes`` tras la espera: lo que el
   turno escribió al cancelarse no se borra sin preguntar (``409 sin_consolidar``);
2. consolidar (solo ``consolidar=si``): si falla, ``502 consolidacion_fallida`` y no se borra;
3. ``history.db``: ``clear`` del scope y las instrucciones de la sesión. NO toca
   ``conversation_identity``: de ahí se recupera el dueño cuando llega un ``bg-N`` a una
   sesión ya borrada;
4. ficheros: filas de la sesión y, solo si ninguna otra fila (de nadie) usa esa ruta, el
   fichero en disco (el almacén es por sha256 y se comparte);
5. eventos durables, cursor de leído y fila de ``sesiones`` (una transacción): los eventos
   llevan el contenido de la conversación;
6. ``session.deleted`` durable a todos los dispositivos del usuario.

La fila de ``sesiones`` se borra la última: si algo falla a mitad, un reintento converge
(el historial vacío ya no tiene pendientes) en vez de dejar una sesión fantasma sin datos.

La Bandeja se borra como cualquier sesión y se recrea sola en el siguiente listado.

Las delegaciones en vuelo (``bg-N``) de la sesión borrada NO se cancelan (decisión): su
resultado sigue llegando a la Bandeja del usuario con la nota (camino de entrega proactiva,
vía ``conversation_identity``). Su turno de entrega puede dejar unas filas en el scope
borrado de ``history.db``; la app no las ve (la sesión ya no existe).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from inaki.channels.gateway.auth import CHANNEL
from inaki.channels.gateway.errors import ErrorApi
from inaki.channels.gateway.files import SqliteFiles
from inaki.channels.gateway.hub import EventHub
from inaki.channels.gateway.instructions import SessionInstructions
from inaki.channels.gateway.ports import ReachableAgent
from inaki.channels.gateway.sessions import Session, SqliteSessions
from inaki.channels.gateway.turns import TurnManager
from inaki.shared.identity import IdentityScope

logger = logging.getLogger(__name__)

TURN_WAIT_SECONDS = 30.0
"""Cuánto espera el borrado a que termine el turno cancelado antes de rendirse con 409."""


class DeletionService:
    def __init__(
        self,
        *,
        sessions: SqliteSessions,
        files: SqliteFiles,
        hub: EventHub,
        turns: TurnManager,
        agents: Mapping[str, ReachableAgent],
        instructions: SessionInstructions,
        turn_wait: float = TURN_WAIT_SECONDS,
    ) -> None:
        self._sessions = sessions
        self._files = files
        self._hub = hub
        self._turns = turns
        self._agents = agents
        self._instructions = instructions
        self._wait = turn_wait

    async def delete(self, session: Session, consolidate: bool | None) -> bool:
        """Borra la sesión del usuario y devuelve si se consolidó antes.

        ``consolidar``: ``True`` aprende antes de borrar, ``False`` borra sin aprender y
        ``None`` (sin parámetro) borra solo si no hay nada sin consolidar.

        Raises:
            ErrorApi: ``409 sin_consolidar`` (con ``pendientes``), ``409 turno_en_curso`` o
                ``502 consolidacion_fallida``. Con cualquiera de ellos no se borró nada.
        """
        # La marca va ANTES de cancelar: desde aquí nadie lanza trabajo nuevo sobre la sesión
        # (un mensaje en vuelo recibe 409 ``sesion_borrandose``) y se suelta pase lo que pase.
        self._turns.mark_being_deleted(session)
        try:
            return await self._delete(session, consolidate)
        finally:
            self._turns.release_being_deleted(session)

    async def _delete(self, session: Session, consolidate: bool | None) -> bool:
        agent = self._agents[session.agent_id]
        sid = session.session_id
        conversation = IdentityScope(CHANNEL, sid)
        consolidator = agent.consolidate_memory

        if consolidate is None and consolidator is not None:
            # Antes de cancelar nada: si el usuario va a decidir, su turno sigue vivo.
            await self._require_consolidated(consolidator, conversation)

        was_running = self._turns.has_turns(session)
        was_running = await self._turns.cancel(session) or was_running
        if not await self._turns.wait_for_session(session, self._wait):
            raise ErrorApi(
                409, "turno_en_curso", "El turno de la sesión no terminó a tiempo: reintentá."
            )
        if was_running and consolidate is None and consolidator is not None:
            # El turno cancelado pudo dejar filas después de la primera medida: preguntar de nuevo.
            await self._require_consolidated(consolidator, conversation)

        consolidated = False
        if consolidate and consolidator is not None:
            try:
                await consolidator.execute(conversation=conversation)
            except Exception as exc:  # noqa: BLE001 — se clasifica; nunca str(exc) al cliente
                logger.error(
                    "Gateway: la consolidación previa al borrado de la sesión %s falló (%s)",
                    sid,
                    type(exc).__name__,
                    exc_info=exc,
                )
                raise ErrorApi(
                    502,
                    "consolidacion_fallida",
                    "No se pudo consolidar la sesión: no se borró nada.",
                ) from None
            consolidated = True

        await agent.history.clear_history(CHANNEL, sid)
        await self._instructions.delete(session)
        directory = Path(agent.agent_config.workspace.path).expanduser().resolve() / "gateway"
        await self._files.delete_session_with_disk(session.user_id, sid, directory)
        await self._sessions.delete(session.user_id, sid)
        await self._hub.publish(session.user_id, "session.deleted", {"session_id": sid}, True)
        # Otra vez, ya sin sesión: un guardado simultáneo pudo escribirlas entre medias.
        await self._instructions.delete(session)
        return consolidated

    @staticmethod
    async def _require_consolidated(consolidator: Any, conversation: IdentityScope) -> None:
        pending = await consolidator.pending(conversation)
        if pending > 0:
            raise ErrorApi(
                409,
                "sin_consolidar",
                "La sesión tiene mensajes sin consolidar en la memoria.",
                {"pendientes": pending},
            )
