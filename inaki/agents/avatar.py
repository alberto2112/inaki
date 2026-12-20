"""Avatar de un agente: ``<carpeta del agente>/avatar.webp``.

Toda subida se reencoda con Pillow (orientación EXIF, recorte cuadrado centrado, 512×512,
WebP): lo que llega nunca se guarda tal cual, así que un fichero de la carpeta siempre es
una imagen que Pillow ya decodificó una vez. Implementa ``IAgentAvatars``.
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import tempfile
from collections.abc import Callable
from pathlib import Path

from PIL import Image, ImageOps

from inaki.kernel.ports.agent_avatar_port import AvatarImage
from inaki.shared.errors import AgentNotFoundError, AvatarTooLargeError, InvalidAvatarImageError

logger = logging.getLogger(__name__)

AVATAR_FILENAME = "avatar.webp"
AVATAR_SIDE = 512
AVATAR_QUALITY = 85
MAX_AVATAR_BYTES = 2 * 1024 * 1024
MAX_SOURCE_PIXELS = 50_000_000
"""Más píxeles que esto no se decodifica (bomba de descompresión en una Pi de 4 GB)."""
VERSION_LENGTH = 12


class AgentAvatars:
    """``agent_dir`` devuelve la carpeta del agente, o ``None`` si no la tiene
    (``AgentRegistry.agent_dir``: ``None`` para desconocidos y sub-agentes)."""

    def __init__(self, agent_dir: Callable[[str], Path | None]) -> None:
        self._agent_dir = agent_dir

    @property
    def max_bytes(self) -> int:
        return MAX_AVATAR_BYTES

    def _file(self, agent_id: str) -> Path:
        folder = self._agent_dir(agent_id)
        if folder is None:
            raise AgentNotFoundError(f"Agente '{agent_id}' no encontrado")
        return folder / AVATAR_FILENAME

    def get(self, agent_id: str) -> AvatarImage | None:
        try:
            data = self._file(agent_id).read_bytes()
        except FileNotFoundError:
            return None
        return AvatarImage(data=data, version=_version_of(data))

    def version(self, agent_id: str) -> str | None:
        image = self.get(agent_id)
        return None if image is None else image.version

    def set(self, agent_id: str, data: bytes) -> str:
        target = self._file(agent_id)
        if len(data) > MAX_AVATAR_BYTES:
            raise AvatarTooLargeError(len(data), MAX_AVATAR_BYTES)
        encoded = _encode(data)
        fd, temporary = tempfile.mkstemp(dir=target.parent, prefix=".avatar-")
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(encoded)
            os.replace(temporary, target)
        except BaseException:
            if os.path.exists(temporary):
                os.unlink(temporary)
            raise
        return _version_of(encoded)

    def remove(self, agent_id: str) -> bool:
        try:
            self._file(agent_id).unlink()
        except FileNotFoundError:
            return False
        return True


def _version_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:VERSION_LENGTH]


def _encode(data: bytes) -> bytes:
    """Los bytes WebP 512×512 de ``data``; ``InvalidAvatarImageError`` si no se puede."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            width, height = image.size
            if width <= 0 or height <= 0 or width * height > MAX_SOURCE_PIXELS:
                raise InvalidAvatarImageError("La imagen tiene demasiados píxeles")
            oriented = ImageOps.exif_transpose(image) or image
            has_alpha = oriented.mode in ("RGBA", "LA", "PA") or (
                oriented.mode == "P" and "transparency" in oriented.info
            )
            converted = oriented.convert("RGBA" if has_alpha else "RGB")
            square = ImageOps.fit(converted, (AVATAR_SIDE, AVATAR_SIDE), Image.Resampling.LANCZOS)
        output = io.BytesIO()
        square.save(output, "WEBP", quality=AVATAR_QUALITY)
        return output.getvalue()
    except InvalidAvatarImageError:
        raise
    except Exception as exc:  # noqa: BLE001 — Pillow lanza de todo según el formato roto
        logger.info("Avatar: imagen no decodificable (%s)", type(exc).__name__)
        raise InvalidAvatarImageError("La imagen no se puede decodificar") from exc
