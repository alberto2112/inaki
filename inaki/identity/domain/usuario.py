"""Entidades ``Usuario`` y ``Vinculo``."""

from __future__ import annotations

import re
from datetime import datetime

from pydantic import BaseModel, ConfigDict, field_validator

from inaki.kernel.domain.identity import Rol

_SLUG_RE = re.compile(r"[a-z0-9-]{2,32}")


def validar_slug(slug: str) -> str:
    """Devuelve el slug o lanza ``ValueError`` si no cumple ``^[a-z0-9-]{2,32}$``."""
    if not _SLUG_RE.fullmatch(slug):
        raise ValueError(
            f"Slug de usuario inválido: {slug!r}. Usá 2 a 32 caracteres de a-z, 0-9 o '-'."
        )
    return slug


class Usuario(BaseModel):
    """La persona. ``agentes=None`` significa todos los agentes."""

    model_config = ConfigDict(frozen=True)

    id: str
    nombre: str
    rol: Rol
    agentes: frozenset[str] | None = None
    creado_en: datetime | None = None
    revocado_en: datetime | None = None

    @field_validator("id")
    @classmethod
    def _id_es_slug(cls, valor: str) -> str:
        return validar_slug(valor)


class Vinculo(BaseModel):
    """Una puerta (``canal``, ``id_externo``) que pertenece a un usuario."""

    model_config = ConfigDict(frozen=True)

    canal: str
    id_externo: str
    usuario_id: str
    etiqueta: str = ""
    creado_en: datetime | None = None
    reetiquetado_en: datetime | None = None
