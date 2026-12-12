"""Entidades ``User`` y ``Link``."""

from __future__ import annotations

import re
from datetime import datetime

from pydantic import BaseModel, ConfigDict, field_validator

from inaki.kernel.domain.identity import UserRole

_SLUG_RE = re.compile(r"[a-z0-9-]{2,32}")


def validate_slug(slug: str) -> str:
    """Devuelve el slug o lanza ``ValueError`` si no cumple ``^[a-z0-9-]{2,32}$``."""
    if not _SLUG_RE.fullmatch(slug):
        raise ValueError(
            f"Slug de usuario inválido: {slug!r}. Usá 2 a 32 caracteres de a-z, 0-9 o '-'."
        )
    return slug


class User(BaseModel):
    """La persona. ``agentes=None`` significa todos los agentes."""

    model_config = ConfigDict(frozen=True)

    id: str
    name: str
    role: UserRole
    agents: frozenset[str] | None = None
    created_at: datetime | None = None
    revoked_at: datetime | None = None

    @field_validator("id")
    @classmethod
    def _id_is_slug(cls, value: str) -> str:
        return validate_slug(value)


class Link(BaseModel):
    """Una puerta (``canal``, ``id_externo``) que pertenece a un usuario."""

    model_config = ConfigDict(frozen=True)

    channel: str
    external_id: str
    user_id: str
    label: str = ""
    created_at: datetime | None = None
    relabeled_at: datetime | None = None
