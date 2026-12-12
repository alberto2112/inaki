"""Tipos compartidos de identidad de usuario.

Viven en ``shared`` porque los consumen el kernel, la memoria, los canales y el
módulo de identidad sin que ninguno dependa del otro.
"""

from __future__ import annotations

import re
from typing import NamedTuple

# Canal reservado: una identidad ``("user", slug)`` agrupa conversaciones de
# canales distintos bajo un mismo usuario. Ningún canal real puede llamarse así.
USER_CHANNEL = "user"

_TOKEN_RE = re.compile(r"^[A-Z2-7]{8}$")


class IdentityScope(NamedTuple):
    """Clave de identidad de un turno: ``(channel, chat_id)``.

    Para un usuario vinculado es ``("user", slug)``; si no, es la propia
    conversación ``(channel, chat_id)``.
    """

    channel: str
    chat_id: str


def looks_like_token(text: str) -> bool:
    """``True`` si el texto tiene forma de token de registro (8 base32, guion opcional)."""
    clean = text.strip().upper()
    if clean.count("-") > 1:
        return False
    if "-" in clean and clean.index("-") != 4:
        return False
    return bool(_TOKEN_RE.match(clean.replace("-", "")))


def normalize_token(text: str) -> str:
    """Forma canónica ``XXXX-XXXX`` en mayúsculas. Asume ``parece_token(texto)``."""
    flat = text.strip().upper().replace("-", "")
    return f"{flat[:4]}-{flat[4:]}"
