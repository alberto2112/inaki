"""Tipos compartidos de identidad de usuario.

Viven en ``shared`` porque los consumen el kernel, la memoria, los canales y el
módulo de identidad sin que ninguno dependa del otro.
"""

from __future__ import annotations

import re
from typing import NamedTuple

# Canal reservado: una identidad ``("user", slug)`` agrupa conversaciones de
# canales distintos bajo un mismo usuario. Ningún canal real puede llamarse así.
CANAL_USUARIO = "user"

_TOKEN_RE = re.compile(r"^[A-Z2-7]{8}$")


class IdentityScope(NamedTuple):
    """Clave de identidad de un turno: ``(channel, chat_id)``.

    Para un usuario vinculado es ``("user", slug)``; si no, es la propia
    conversación ``(channel, chat_id)``.
    """

    channel: str
    chat_id: str


def parece_token(texto: str) -> bool:
    """``True`` si el texto tiene forma de token de registro (8 base32, guion opcional)."""
    limpio = texto.strip().upper()
    if limpio.count("-") > 1:
        return False
    if "-" in limpio and limpio.index("-") != 4:
        return False
    return bool(_TOKEN_RE.match(limpio.replace("-", "")))


def normalizar_token(texto: str) -> str:
    """Forma canónica ``XXXX-XXXX`` en mayúsculas. Asume ``parece_token(texto)``."""
    plano = texto.strip().upper().replace("-", "")
    return f"{plano[:4]}-{plano[4:]}"
