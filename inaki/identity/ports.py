"""Ports del módulo de identidad."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable

from inaki.identity.domain.token import RegistrationToken
from inaki.identity.domain.user import User, Link
from inaki.kernel.domain.identity import UserRole, ResolvedUser


@runtime_checkable
class IIdentityStore(Protocol):
    """Almacén de usuarios, tokens y vínculos. Sin caché: cada lectura va a disco."""

    async def create_user(self, user: User) -> None:
        """Alta. Lanza ``UserAlreadyExistsError`` si el slug ya existe."""
        ...

    async def get_user(self, user_id: str) -> User | None: ...

    async def list_users(self) -> list[User]: ...

    async def revoke_user(self, user_id: str, now_ts: datetime) -> None:
        """Marca al usuario como revocado. Lanza ``UserNotFoundError`` si no existe."""
        ...

    async def delete_user(self, user_id: str) -> None:
        """Borra al usuario con sus tokens y vínculos, en una transacción.

        Lanza ``UserNotFoundError`` si no existe."""
        ...

    async def rename_user(self, user_id: str, name: str) -> None:
        """Lanza ``UserNotFoundError`` si no existe."""
        ...

    async def change_role(self, user_id: str, role: UserRole) -> None:
        """Lanza ``UserNotFoundError`` si no existe."""
        ...

    async def set_agents(self, user_id: str, agents: frozenset[str] | None) -> None:
        """``None`` = todos los agentes. Lanza ``UserNotFoundError`` si no existe."""
        ...

    async def count_active_operators(self) -> int:
        """Operadores no revocados."""
        ...

    async def issue_token(self, token: RegistrationToken) -> None:
        """Guarda el token e invalida el pendiente anterior de ese usuario, atómicamente.

        Lanza ``UserNotFoundError`` si el usuario no existe."""
        ...

    async def invalidate_token(self, sha256: str, now_ts: datetime) -> None:
        """Marca el token como invalidado si seguía pendiente. Idempotente; no falla si no existe."""
        ...

    async def redeem_atomic(
        self, sha256: str, channel: str, external_id: str, label: str, now_ts: datetime
    ) -> tuple[User, Link]:
        """Consume el token y crea el vínculo en UNA transacción.

        Lanza ``InvalidTokenError`` si el token no existe, venció, ya se usó, fue
        invalidado, su usuario está revocado o ``(canal, id_externo)`` ya tiene dueño;
        en todos esos casos el token NO se consume."""
        ...

    async def resolver(self, channel: str, external_id: str) -> ResolvedUser | None:
        """Usuario dueño de la puerta, o ``None`` si no hay vínculo o está revocado."""
        ...

    async def list_links(self, user_id: str) -> list[Link]: ...

    async def mark_relabeled(self, channel: str, external_id: str, now_ts: datetime) -> None: ...

    async def unlink(self, channel: str, external_id: str) -> bool:
        """Borra el vínculo. ``False`` si no existía."""
        ...

    async def list_pending_relabel(self) -> list[Link]:
        """Vínculos sin ``reetiquetado_en`` de usuarios no revocados."""
        ...


@runtime_checkable
class ILinkRelabeler(Protocol):
    """Completa el reetiquetado de un vínculo recién creado."""

    async def execute(self, link: Link) -> bool:
        """``True`` si el reetiquetado quedó completo (y marcado en el almacén)."""
        ...


@runtime_checkable
class IMessageDelivery(Protocol):
    """Entrega un texto por una puerta de un usuario (el aviso de vínculo nuevo)."""

    async def send(self, target: str, text: str, *, agent_id: str) -> None:
        """``destino`` es ``"<canal>:<id_externo>"``. No debe persistir en el historial."""
        ...
