"""Port del avatar de un agente: una imagen en la carpeta del agente."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable


@dataclass(frozen=True)
class AvatarImage:
    """Los bytes (WebP) del avatar y su versión, leídos JUNTOS: un ETag calculado en otra
    lectura podría no corresponder a los bytes servidos si el fichero cambió en medio."""

    data: bytes
    version: str


@runtime_checkable
class IAgentAvatars(Protocol):
    """Guarda y sirve el avatar de los agentes principales.

    Es síncrono (fichero pequeño): un consumidor async lo llama con ``asyncio.to_thread``.
    Un agente desconocido, o un sub-agente (sin carpeta), lanza ``AgentNotFoundError``.
    """

    @property
    def max_bytes(self) -> int:
        """Tamaño máximo (bytes) del cuerpo de una subida; un canal lo usa para cortar la
        lectura antes de llamar a ``set``."""
        ...

    def get(self, agent_id: str) -> AvatarImage | None:
        """El avatar (bytes WebP y versión, de una sola lectura), o ``None`` si no hay."""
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
