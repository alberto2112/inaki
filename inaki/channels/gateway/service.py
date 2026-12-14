"""Casos de uso de sesiones: crear, listar, renombrar, leídos, instrucciones y la Bandeja.

Es la API que el resto del canal (turno, proactivos) reutiliza: ``bandeja()`` entrega la
Bandeja de ``(usuario, agente)`` creándola —y avisando ``session.created``— la primera vez.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from typing import Any

from inaki.channels.gateway.hub import EventHub
from inaki.channels.gateway.sessions import (
    INBOX_TYPE,
    PERSISTENT_TYPE,
    Session,
    SqliteSessions,
)


class SessionNotFoundError(Exception):
    """La sesión no existe o es de otro usuario (indistinguibles a propósito)."""


class InboxNotRenamableError(Exception):
    """La Bandeja tiene título fijo."""


def session_to_json(session: Session, unread_items: int = 0) -> dict[str, Any]:
    return {
        "session_id": session.session_id,
        "agent_id": session.agent_id,
        "tipo": session.kind,
        "titulo": session.title,
        "creada": session.created.isoformat(),
        "actualizada": session.updated.isoformat(),
        "no_leidos": unread_items,
    }


async def announce_session(
    sessions: SqliteSessions, hub: EventHub, user_id: str, session_id: str
) -> None:
    """``session.updated`` con la sesión tal como quedó y sus no leídos.

    Va DESPUÉS de cada ``message.created`` de la sesión: el contador sale de esos eventos y
    ``actualizada`` del ``touch``, así la app reordena la lista, la pone en negrita y muestra
    el contador sin pedir ``GET /v1/sessions``. Es durable: un reconectado lo recupera.
    """
    session = await sessions.get(user_id, session_id)
    if session is None:  # se borró entre medias
        return
    unread_items = (await sessions.unread_items(user_id)).get(session_id, 0)
    await hub.publish(
        user_id, "session.updated", {"session": session_to_json(session, unread_items)}, True
    )


class SessionInstructions:
    """Fuente de instrucciones por conversación del canal (``IConversationInstructions``).

    El ``chat_id`` de un turno del gateway es la ``session_id``. Una id que no es de una
    sesión persistente (un turno efímero) no tiene instrucciones.
    """

    def __init__(self, sessions: SqliteSessions) -> None:
        self._sessions = sessions

    async def instructions(self, chat_id: str) -> str:
        return await self._sessions.instructions(chat_id)


class SessionService:
    def __init__(
        self,
        sessions: SqliteSessions,
        hub: EventHub,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._sessions = sessions
        self._hub = hub
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    async def inbox(self, user_id: str, agent_id: str) -> Session:
        """La Bandeja de ``(usuario, agente)``; la crea (y avisa) la primera vez.

        El llamador ya validó que el usuario tenga permitido el agente.
        """
        session, created = await self._sessions.ensure_inbox(user_id, agent_id, self._clock())
        if created:
            await self._hub.publish(
                user_id, "session.created", {"session": session_to_json(session)}, True
            )
        return session

    async def create(self, user_id: str, agent_id: str) -> Session:
        session = await self._sessions.create(
            user_id, agent_id, PERSISTENT_TYPE, None, self._clock()
        )
        await self._hub.publish(
            user_id, "session.created", {"session": session_to_json(session)}, True
        )
        return session

    async def list_items(
        self, user_id: str, allowed_agents: Iterable[str]
    ) -> list[tuple[Session, int]]:
        """Sesiones del usuario con sus no leídos; crea la Bandeja de cada agente permitido."""
        allowed = set(allowed_agents)
        for agent_id in sorted(allowed):
            await self.inbox(user_id, agent_id)
        unread_items = await self._sessions.unread_items(user_id)
        return [
            (s, unread_items.get(s.session_id, 0))
            for s in await self._sessions.list_items(user_id)
            if s.agent_id in allowed
        ]

    async def get(self, user_id: str, session_id: str) -> Session:
        session = await self._sessions.get(user_id, session_id)
        if session is None:
            raise SessionNotFoundError(session_id)
        return session

    async def rename(self, user_id: str, session_id: str, title: str) -> Session:
        actual = await self.get(user_id, session_id)
        if actual.kind == INBOX_TYPE:
            raise InboxNotRenamableError(session_id)
        new = await self._sessions.rename(user_id, session_id, title, self._clock())
        if new is None:  # se borró entre medias
            raise SessionNotFoundError(session_id)
        unread_items = (await self._sessions.unread_items(user_id)).get(session_id, 0)
        await self._hub.publish(
            user_id, "session.updated", {"session": session_to_json(new, unread_items)}, True
        )
        return new

    async def set_unread(self, user_id: str, session_id: str, unread: bool) -> int:
        """Fija el estado (no lo alterna), así repetirlo da lo mismo: ``True`` marca la
        sesión como no leída; ``False`` la deja leída hasta el último evento. Avisa y
        devuelve los no leídos."""
        await self.get(user_id, session_id)
        if unread:
            await self._sessions.mark_unread(user_id, session_id)
        else:
            seq = await self._sessions.last_seq(user_id)
            await self._sessions.mark_read(user_id, session_id, seq)
        unread_items = (await self._sessions.unread_items(user_id)).get(session_id, 0)
        await self._hub.publish(
            user_id, "unread.changed", {"session_id": session_id, "no_leidos": unread_items}, True
        )
        return unread_items

    async def get_instructions(self, user_id: str, session_id: str) -> str:
        session = await self.get(user_id, session_id)
        return await self._sessions.instructions(session.session_id)

    async def set_instructions(self, user_id: str, session_id: str, text: str) -> str:
        """Fija (no acumula) las instrucciones de la sesión; ``""`` las borra. Devuelve
        las que quedaron. La Bandeja también las admite."""
        await self.get(user_id, session_id)
        await self._sessions.set_instructions(user_id, session_id, text)
        return await self._sessions.instructions(session_id)

    async def mark_read(self, user_id: str, session_id: str, seq: int) -> int:
        """Avanza el cursor de leído (nunca retrocede), avisa y devuelve los no leídos."""
        await self.get(user_id, session_id)
        await self._sessions.mark_read(user_id, session_id, seq)
        unread_items = (await self._sessions.unread_items(user_id)).get(session_id, 0)
        await self._hub.publish(
            user_id, "unread.changed", {"session_id": session_id, "no_leidos": unread_items}, True
        )
        return unread_items
