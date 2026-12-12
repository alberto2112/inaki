"""Puerto para que un canal aporte instrucciones propias de una conversación.

Un canal que es dueño de sus conversaciones (el gateway con sus sesiones) registra una
fuente en ``RunAgentUseCase.registrar_instrucciones_de_canal``. En cada turno cuyo scope
es ``(ese canal, chat_id)`` el kernel le pide el texto y, si no está vacío, lo añade al
system prompt como una sección más. Vale para TODO turno de ese scope —el del usuario,
un recordatorio que vuelve a la conversación, el resultado ``[bg-N]`` de una
delegación— porque la consulta la hace el kernel, no el inbound adapter.

Los canales que no registran fuente no cambian en nada.
"""

from __future__ import annotations

from typing import Protocol


class IInstruccionesDeConversacion(Protocol):
    async def instrucciones(self, chat_id: str) -> str:
        """Texto de las instrucciones de la conversación ``chat_id``; ``""`` si no tiene."""
        ...
