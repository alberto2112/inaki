"""
Fuentes de mensajes en vuelo para el tool loop (in-flight-message-injection).

El tool loop drena, en los checkpoints A, B y C, los mensajes ``role=user`` que
llegaron mientras el turno corría. De dónde salen depende del turno:

- ``InflightFromHistory``: turno persistente. El inbound adapter persistió el
  mensaje en ``history.db``; se leen las filas con rowid > cursor. El cursor es
  por rowid MONOTÓNICO, nunca un conteo sobre la vista ventaneada (invariante
  ``in-flight-message-injection``).
- ``InflightQueue``: turno efímero. Nada se escribe en ``history.db``: el canal
  encola el mensaje en memoria y el loop lo drena desde ahí.
"""

from __future__ import annotations

from typing import Protocol

from inaki.kernel.ports.history_port import IHistoryStore
from inaki.kernel.ports.scope_registry_port import Scope
from inaki.shared.message import Message


class IInflightSource(Protocol):
    """Lo que el tool loop drena en cada checkpoint."""

    async def pending(self) -> list[Message]:
        """Devuelve los mensajes nuevos desde el último drain y los consume."""
        ...


class InflightQueue:
    """Cola en memoria de mensajes en vuelo, para un turno que no persiste."""

    def __init__(self) -> None:
        self._queue: list[Message] = []

    def enqueue(self, message: Message) -> None:
        self._queue.append(message)

    async def pending(self) -> list[Message]:
        drained, self._queue = self._queue, []
        return drained


class InflightFromHistory:
    """Drain desde ``history.db`` con cursor por rowid monotónico."""

    def __init__(self, history: IHistoryStore, scope: Scope, cursor: int) -> None:
        self._history = history
        self._scope = scope
        self._cursor = cursor

    @classmethod
    async def create(
        cls, history: IHistoryStore, scope: Scope, cursor: int | None
    ) -> InflightFromHistory:
        """Arranca en ``cursor``; sin cursor, en el MAX(id) del scope.

        Lo ideal es que el caller pase el id del user_msg recién persistido
        (baseline exacto). Si no, nada anterior al arranque del loop es nuevo.
        """
        if cursor is None:
            agent_id, channel, chat_id = scope
            cursor = await history.last_row_id(agent_id, channel=channel, chat_id=chat_id)
        return cls(history, scope, cursor)

    async def pending(self) -> list[Message]:
        agent_id, channel, chat_id = self._scope
        self._cursor, new = await self._history.load_user_messages_since(
            agent_id, self._cursor, channel=channel, chat_id=chat_id
        )
        return new
