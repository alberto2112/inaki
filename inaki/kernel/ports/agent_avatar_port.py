"""Port del avatar de un agente: una imagen en la carpeta del agente."""

from __future__ import annotations

from typing import Protocol, runtime_checkable


@runtime_checkable
class IAgentAvatars(Protocol):
    """Guarda y sirve el avatar de los agentes principales.

    Es síncrono (fichero pequeño): un consumidor async lo llama con ``asyncio.to_thread``.
    Un agente desconocido, o un sub-agente (sin carpeta), lanza ``AgentNotFoundError``.
    """

    def get(self, agent_id: str) -> bytes | None:
        """Los bytes del avatar (WebP), o ``None`` si el agente no tiene."""
        ...

    def version(self, agent_id: str) -> str | None:
        """12 hex del sha256 del fichero guardado, o ``None`` si no hay avatar."""
        ...

    def set(self, agent_id: str, data: bytes) -> str:
        """Reencoda la imagen (cuadrada, 512×512, WebP), la guarda y devuelve su versión.

        Lanza ``AvatarTooLargeError`` o ``InvalidAvatarImageError``; en ambos casos no
        escribe nada.
        """
        ...

    def remove(self, agent_id: str) -> bool:
        """Borra el avatar; ``True`` si había uno."""
        ...
