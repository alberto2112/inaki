"""Token de registro: generación, hash y entidad persistida.

El texto del token NUNCA se persiste ni se loguea: solo vive en ``GeneratedToken``
(oculto en ``repr``/``str``) hasta que se entrega a quien lo va a canjear. Lo que se
guarda es el sha256 de su forma normalizada ``XXXX-XXXX``.
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict

from inaki.shared.identity import normalize_token

_BASE32_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"
_LENGTH = 8


class TokenOrigin(StrEnum):
    INVITATION = "invitacion"
    SELF_SERVICE = "autoservicio"


def hash_token(text: str) -> str:
    """sha256 hexadecimal de la forma normalizada (``XXXX-XXXX`` en mayúsculas)."""
    return hashlib.sha256(normalize_token(text).encode("utf-8")).hexdigest()


class GeneratedToken:
    """Token recién emitido: el texto en claro y su hash.

    ``repr`` y ``str`` ocultan el texto para que no se cuele en un log; la única
    forma de leerlo es ``display()``, y solo debe usarla quien lo entrega.
    """

    __slots__ = ("_text", "sha256")

    def __init__(self, text: str) -> None:
        self._text = normalize_token(text)
        self.sha256 = hash_token(self._text)

    def display(self) -> str:
        """El token en claro, ``XXXX-XXXX``."""
        return self._text

    def __repr__(self) -> str:
        return f"TokenGenerado(sha256={self.sha256[:8]}…, texto=<oculto>)"

    __str__ = __repr__


def generate_token() -> GeneratedToken:
    """Genera un token de 8 caracteres base32 con ``secrets`` (unos 40 bits)."""
    flat = "".join(secrets.choice(_BASE32_ALPHABET) for _ in range(_LENGTH))
    return GeneratedToken(f"{flat[:4]}-{flat[4:]}")


class RegistrationToken(BaseModel):
    """Fila de ``tokens``: la llave (por hash) para dar de alta UNA puerta."""

    model_config = ConfigDict(frozen=True)

    sha256: str
    user_id: str
    source: TokenOrigin
    created_at: datetime
    expires: datetime
    used_at: datetime | None = None
    invalidated_at: datetime | None = None
