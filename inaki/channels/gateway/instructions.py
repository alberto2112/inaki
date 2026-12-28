"""Instrucciones de una sesión: viven en el ``history.db`` de su agente, como en todo canal.

Antes se guardaban en ``gateway.db`` (``instrucciones_sesion``). Las filas que queden allí
pasan al historial con ``migrate`` (en cada arranque del canal) o al leer o escribir las de
esa sesión, que es lo que cubre al CLI con el daemon parado.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping

from inaki.channels.gateway.auth import CHANNEL
from inaki.channels.gateway.ports import InstructionsStore
from inaki.channels.gateway.service import SessionNotFoundError
from inaki.channels.gateway.sessions import LegacyInstructions, Session, SqliteSessions
from inaki.shared.identity import IdentityScope

logger = logging.getLogger(__name__)


class SessionInstructions:
    """``stores``: el historial de cada agente. Pedir uno que no está es ``KeyError``."""

    def __init__(self, sessions: SqliteSessions, stores: Mapping[str, InstructionsStore]) -> None:
        self._sessions = sessions
        self._stores = stores

    async def load(self, session: Session) -> str:
        store = self._stores[session.agent_id]
        await self._adopt_pending(session)
        return await store.load_instructions(session.agent_id, _scope(session.session_id))

    async def save(self, session: Session, text: str) -> str:
        """Fija (no acumula) las instrucciones; ``""`` las borra. Devuelve las que quedaron."""
        store = self._stores[session.agent_id]
        scope = _scope(session.session_id)
        await self._adopt_pending(session)
        await store.save_instructions(session.agent_id, scope, text)
        # Son dos bases sin transacción común: si la sesión se borró entre medias, lo recién
        # escrito no puede sobrevivirla.
        if await self._sessions.get(session.user_id, session.session_id) is None:
            await store.save_instructions(session.agent_id, scope, "")
            raise SessionNotFoundError(session.session_id)
        return await store.load_instructions(session.agent_id, scope)

    async def delete(self, session: Session) -> None:
        store = self._stores[session.agent_id]
        await store.save_instructions(session.agent_id, _scope(session.session_id), "")

    async def migrate(self) -> int:
        """Pasa al historial lo que quede en ``gateway.db``; devuelve cuántas filas movió.

        Un fallo no impide el arranque: se loguea y la fila se queda para el próximo.
        """
        try:
            pending = await self._sessions.legacy_instructions()
        except Exception as exc:  # noqa: BLE001 — el arranque del canal sigue
            logger.error(
                "Gateway: no se pudieron pasar las instrucciones de sesión a history.db "
                "(lectura de gateway.db: %s); esas sesiones responden sin ellas",
                type(exc).__name__,
            )
            return 0
        moved = 0
        for row in pending:
            if row.agent_id not in self._stores:
                continue
            try:
                await self._adopt(row)
            except Exception as exc:  # noqa: BLE001 — una sesión no frena a las demás
                logger.error(
                    "Gateway: no se pudieron pasar a history.db las instrucciones de la sesión "
                    "%s del agente %s (%s); responde sin ellas",
                    row.session_id,
                    row.agent_id,
                    type(exc).__name__,
                )
                continue
            moved += 1
        if moved:
            logger.info("Gateway: instrucciones de %d sesiones pasadas a history.db", moved)
        return moved

    async def _adopt_pending(self, session: Session) -> None:
        for row in await self._sessions.legacy_instructions(session.session_id):
            await self._adopt(row)

    async def _adopt(self, row: LegacyInstructions) -> None:
        """Copia y DESPUÉS borra: un corte entre medias repite la copia, nunca la pierde."""
        await self._stores[row.agent_id].save_instructions(
            row.agent_id, _scope(row.session_id), row.text, only_if_absent=True
        )
        await self._sessions.drop_legacy_instructions(row.session_id)


def _scope(session_id: str) -> IdentityScope:
    return IdentityScope(CHANNEL, session_id)
