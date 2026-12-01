"""Ports de identidad que consume el kernel."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from inaki.kernel.domain.identity import UsuarioResuelto
from inaki.shared.identity import IdentityScope


@runtime_checkable
class IIdentityGate(Protocol):
    """Resuelve quién es el remitente de un canal y canjea sus tokens de registro.

    Lo consume la compuerta de un canal. ``canjear`` lanza ``TokenInvalidoError`` si el
    token no sirve y ``CanjesAgotadosError`` si la puerta agotó sus intentos.
    """

    async def resolver(self, canal: str, id_externo: str) -> UsuarioResuelto | None:
        """El usuario dueño de la puerta, o ``None`` si no hay vínculo o está revocado."""
        ...

    async def esta_bloqueado(self, canal: str, id_externo: str) -> bool:
        """``True`` si la puerta agotó sus canjes fallidos: el canal debe callarse."""
        ...

    async def canjear(
        self, token: str, canal: str, id_externo: str, etiqueta: str, *, agent_id: str
    ) -> UsuarioResuelto:
        """Vincula la puerta al dueño del token."""
        ...


@runtime_checkable
class IReetiquetadorDeIdentidad(Protocol):
    """Reetiqueta la memoria de una conversación a la identidad del usuario."""

    async def reetiquetar(
        self, agent_id: str, origen: IdentityScope, destino: IdentityScope
    ) -> int: ...
