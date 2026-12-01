"""Dominio de identidad en el kernel: rol y usuario resuelto."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict


class Rol(StrEnum):
    OPERADOR = "operador"
    INVITADO = "invitado"


class UsuarioResuelto(BaseModel):
    """Usuario ya resuelto desde un ``(canal, id_externo)``.

    ``agentes=None`` significa todos los agentes; una tupla restringe el acceso.
    """

    model_config = ConfigDict(frozen=True)

    usuario_id: str
    nombre: str
    rol: Rol
    agentes: tuple[str, ...] | None = None

    def permite(self, agent_id: str) -> bool:
        return self.agentes is None or agent_id in self.agentes
