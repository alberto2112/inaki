"""Token de registro: generación, hash y entidad persistida.

El texto del token NUNCA se persiste ni se loguea: solo vive en ``TokenGenerado``
(oculto en ``repr``/``str``) hasta que se entrega a quien lo va a canjear. Lo que se
guarda es el sha256 de su forma normalizada ``XXXX-XXXX``.
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict

from inaki.shared.identity import normalizar_token

_ALFABETO_BASE32 = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"
_LARGO = 8


class OrigenToken(StrEnum):
    INVITACION = "invitacion"
    AUTOSERVICIO = "autoservicio"


def hashear_token(texto: str) -> str:
    """sha256 hexadecimal de la forma normalizada (``XXXX-XXXX`` en mayúsculas)."""
    return hashlib.sha256(normalizar_token(texto).encode("utf-8")).hexdigest()


class TokenGenerado:
    """Token recién emitido: el texto en claro y su hash.

    ``repr`` y ``str`` ocultan el texto para que no se cuele en un log; la única
    forma de leerlo es ``mostrar()``, y solo debe usarla quien lo entrega.
    """

    __slots__ = ("_texto", "sha256")

    def __init__(self, texto: str) -> None:
        self._texto = normalizar_token(texto)
        self.sha256 = hashear_token(self._texto)

    def mostrar(self) -> str:
        """El token en claro, ``XXXX-XXXX``."""
        return self._texto

    def __repr__(self) -> str:
        return f"TokenGenerado(sha256={self.sha256[:8]}…, texto=<oculto>)"

    __str__ = __repr__


def generar_token() -> TokenGenerado:
    """Genera un token de 8 caracteres base32 con ``secrets`` (unos 40 bits)."""
    plano = "".join(secrets.choice(_ALFABETO_BASE32) for _ in range(_LARGO))
    return TokenGenerado(f"{plano[:4]}-{plano[4:]}")


class TokenDeRegistro(BaseModel):
    """Fila de ``tokens``: la llave (por hash) para dar de alta UNA puerta."""

    model_config = ConfigDict(frozen=True)

    sha256: str
    usuario_id: str
    origen: OrigenToken
    creado_en: datetime
    expira: datetime
    usado_en: datetime | None = None
    invalidado_en: datetime | None = None
