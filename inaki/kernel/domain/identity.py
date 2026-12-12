"""Dominio de identidad en el kernel: rol y usuario resuelto."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict


class UserRole(StrEnum):
    """Rol de un usuario. El valor se persiste en ``identity.db``: no renombrar sin migración."""

    OPERATOR = "operator"
    GUEST = "guest"


class ResolvedUser(BaseModel):
    """Usuario ya resuelto desde un ``(canal, id_externo)``.

    ``agentes=None`` significa todos los agentes; una tupla restringe el acceso.
    """

    model_config = ConfigDict(frozen=True)

    user_id: str
    name: str
    role: UserRole
    agents: tuple[str, ...] | None = None

    def allows(self, agent_id: str) -> bool:
        return self.agents is None or agent_id in self.agents
