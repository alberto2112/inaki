"""ManageUsersUseCase — alta, tokens y administración de usuarios.

La capacidad se implementa UNA vez y la exponen la tool ``users`` y el CLI
``inaki users``. Solo toca ``identity.db``: no reetiqueta ni avisa (eso ocurre en el
canje, que corre en el daemon). ``unlink`` borra el vínculo y NO devuelve los
recuerdos a la conversación: ya son de la persona.

Los tokens que emite este use case son de ``invitacion`` (vida larga) salvo que quien
llama pida ``autoservicio`` (el token propio de la tool, vida corta).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta, timezone

from inaki.identity.domain.token import (
    TokenOrigin,
    RegistrationToken,
    GeneratedToken,
    generate_token,
)
from inaki.identity.domain.user import User, Link, validate_slug
from inaki.identity.ports import IIdentityStore
from inaki.identity.rate_limit import Clock
from inaki.identity.settings import IdentitySettings
from inaki.kernel.domain.identity import UserRole
from inaki.shared.errors import UserNotFoundError


def normalize_agents(value: str | Iterable[str] | None) -> frozenset[str] | None:
    """La regla ÚNICA de los agentes de un usuario (CLI y tool pasan lo crudo acá).

    ``None``, ``""``, ``"todos"``, ``["todos"]`` o una lista vacía → ``None`` = todos
    los agentes. Un
    string se separa por comas (``"dev,ops"`` son dos agentes, no un set de letras).
    Si quedan solo separadores o blancos (``","``, ``[" "]``) es un error de tipeo:
    ``ValueError``, ni "todos" ni "ninguno" en silencio. Cada nombre es un ``str``.
    """
    if value is None:
        return None
    raw: list[object]
    if isinstance(value, str):
        if value.strip().lower() in ("", "todos"):
            return None
        raw = list(value.split(","))
    else:
        try:
            raw = list(value)
        except TypeError:
            raise ValueError("Los agentes van como lista de nombres o 'a,b'.") from None
        if not raw or (
            len(raw) == 1 and isinstance(raw[0], str) and raw[0].strip().lower() == "todos"
        ):
            return None
    if any(not isinstance(a, str) for a in raw):
        raise ValueError("Los agentes tienen que ser nombres (texto).")
    names = frozenset(a.strip() for a in raw if isinstance(a, str) and a.strip())
    if not names:
        raise ValueError("Lista de agentes vacía: nombrá al menos uno o usá 'todos'.")
    return names


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


class ManageUsersUseCase:
    def __init__(
        self, *, store: IIdentityStore, settings: IdentitySettings, clock: Clock = _now_utc
    ) -> None:
        self._store = store
        self._settings = settings
        self._clock = clock

    async def add(
        self,
        user_id: str,
        *,
        name: str | None = None,
        operator: bool = False,
        agents: str | Iterable[str] | None = None,
    ) -> tuple[User, GeneratedToken]:
        """Da de alta al usuario y emite su primer token (de invitación).

        ``agentes`` sigue ``normalize_agents``. Lanza ``ValueError`` si el slug o los
        agentes no son válidos y ``UserAlreadyExistsError`` si ya existe.
        """
        validate_slug(user_id)
        user = User(
            id=user_id,
            name=name or user_id,
            role=UserRole.OPERATOR if operator else UserRole.GUEST,
            agents=normalize_agents(agents),
            created_at=self._clock(),
        )
        await self._store.create_user(user)
        return user, await self.token(user_id)

    async def token(
        self, user_id: str, *, source: TokenOrigin = TokenOrigin.INVITATION
    ) -> GeneratedToken:
        """Emite un token nuevo (invalida el pendiente anterior del usuario).

        Lanza ``UserNotFoundError`` si no existe o está revocado.
        """
        user = await self.show(user_id)
        if user.revoked_at is not None:
            raise UserNotFoundError(f"El usuario '{user_id}' está revocado.")
        now_ts = self._clock()
        if source == TokenOrigin.SELF_SERVICE:
            lifetime = timedelta(minutes=self._settings.token_ttl_self_service_minutes)
        else:
            lifetime = timedelta(hours=self._settings.token_ttl_invitation_hours)
        generated = generate_token()
        await self._store.issue_token(
            RegistrationToken(
                sha256=generated.sha256,
                user_id=user_id,
                source=source,
                created_at=now_ts,
                expires=now_ts + lifetime,
            )
        )
        return generated

    async def invalidate(self, token: GeneratedToken) -> None:
        """Invalida un token emitido que no se pudo entregar (nadie lo recibió)."""
        await self._store.invalidate_token(token.sha256, self._clock())

    async def list(self) -> Sequence[User]:
        return await self._store.list_users()

    async def show(self, user_id: str) -> User:
        user = await self._store.get_user(user_id)
        if user is None:
            raise UserNotFoundError(f"No existe el usuario '{user_id}'.")
        return user

    async def links(self, user_id: str) -> Sequence[Link]:
        await self.show(user_id)
        return await self._store.list_links(user_id)

    async def unlink(self, channel: str, external_id: str) -> bool:
        """Borra el vínculo. ``False`` si esa puerta no estaba vinculada."""
        return await self._store.unlink(channel, external_id)

    async def role(self, user_id: str, role: UserRole) -> None:
        await self._store.change_role(user_id, role)

    async def agents(self, user_id: str, agents: str | Iterable[str] | None) -> None:
        """Regla de ``normalize_agents`` (``None``/``"todos"`` = todos los agentes)."""
        await self._store.set_agents(user_id, normalize_agents(agents))

    async def rename(self, user_id: str, name: str) -> None:
        await self._store.rename_user(user_id, name)

    async def revoke(self, user_id: str) -> None:
        """Revoca al usuario: deja de resolver y de ser operador, al instante."""
        await self._store.revoke_user(user_id, self._clock())

    async def remove(self, user_id: str) -> None:
        """Borra al usuario de ``identity.db`` (fila, tokens y vínculos) y libera su ID.

        No toca ``history`` ni ``memory``: lo ya reetiquetado con esta identidad queda
        con ese ``usuario_id`` y lo recupera quien se dé de alta con el mismo ID.
        Lanza ``UserNotFoundError`` si no existe."""
        await self._store.delete_user(user_id)

    async def count_operators(self) -> int:
        """Operadores activos (los revocados no cuentan); el arranque avisa si es 0."""
        return await self._store.count_active_operators()
