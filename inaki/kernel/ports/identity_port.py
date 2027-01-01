"""Ports de identidad que consume el kernel."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from inaki.kernel.domain.identity import ResolvedUser
from inaki.shared.identity import IdentityScope


@runtime_checkable
class IIdentityGate(Protocol):
    """Resuelve quién es el remitente de un canal, canjea sus tokens de registro y lo desvincula.

    Lo consume la compuerta de un canal, que decide quién puede pedir ``unlink``. ``redeem``
    lanza ``InvalidTokenError`` si el token no sirve y ``RedemptionsExhaustedError`` si la
    puerta agotó sus intentos.
    """

    async def resolver(self, channel: str, external_id: str) -> ResolvedUser | None:
        """El usuario dueño de la puerta, o ``None`` si no hay vínculo o está revocado."""
        ...

    async def is_blocked(self, channel: str, external_id: str) -> bool:
        """``True`` si la puerta agotó sus canjes fallidos: el canal debe callarse."""
        ...

    async def redeem(
        self, token: str, channel: str, external_id: str, label: str, *, agent_id: str
    ) -> ResolvedUser:
        """Vincula la puerta al dueño del token."""
        ...

    async def unlink(self, channel: str, external_id: str) -> bool:
        """Borra el vínculo de la puerta. ``False`` si no existía."""
        ...


@runtime_checkable
class IIdentityRelabeler(Protocol):
    """Reetiqueta la memoria de una conversación a la identidad del usuario."""

    async def relabel(self, agent_id: str, source: IdentityScope, target: IdentityScope) -> int: ...
