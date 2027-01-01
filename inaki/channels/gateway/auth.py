"""Autenticación de dispositivo: ``Authorization: Bearer <token>`` → dispositivo → usuario.

El token de dispositivo se guarda como sha256; el dueño sale de la compuerta de
identidad (``("gateway", device_id)``). Sin vínculo (``unlink``) o con el usuario
revocado, el token deja de servir en la petición siguiente.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from fastapi import Depends

from inaki.channels.gateway.errors import ErrorApi
from inaki.channels.gateway.store import Device, SqliteDevices
from inaki.kernel.domain.identity import ResolvedUser, UserRole
from inaki.kernel.ports.identity_port import IIdentityGate

CHANNEL = "gateway"


class UnauthenticatedError(Exception):
    """Token ausente, desconocido o sin vínculo vigente. Responde 401."""


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def generate_device_token() -> str:
    return secrets.token_urlsafe(32)


def generate_device_id() -> str:
    return secrets.token_hex(8)


def extract_bearer(header: str | None) -> str | None:
    """El token de ``Authorization: Bearer <token>``, o ``None`` si no hay uno usable."""
    if not header:
        return None
    schema, _, value = header.partition(" ")
    value = value.strip()
    if schema.lower() != "bearer" or not value:
        return None
    return value


@dataclass(frozen=True)
class Authenticated:
    device: Device
    user: ResolvedUser


class Authenticator:
    def __init__(
        self,
        store: SqliteDevices,
        identity_gate: IIdentityGate,
        *,
        on_removed: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self._store = store
        self._on_removed = on_removed
        self._gate = identity_gate

    async def authenticate(self, header: str | None) -> Authenticated:
        token = extract_bearer(header)
        if token is None:
            raise UnauthenticatedError("Falta el token de dispositivo (Authorization: Bearer).")
        digest = hash_token(token)
        device = await self._store.find_by_hash(digest)
        if device is None or not hmac.compare_digest(device.token_sha256, digest):
            raise UnauthenticatedError("Token de dispositivo desconocido.")
        user = await self._gate.resolver(CHANNEL, device.device_id)
        if user is None:
            # Desvincular y revocar no tienen vuelta atrás: la fila se purga para que el
            # token no reviva si alguien re-vincula a mano el mismo ``device_id``.
            await self._store.delete(device.device_id)
            if self._on_removed is not None:
                await self._on_removed(device.device_id)
            raise UnauthenticatedError("El dispositivo ya no está vinculado a un usuario.")
        await self._store.touch(device.device_id)
        return Authenticated(device=device, user=user)


def ensure_operator(user: ResolvedUser) -> None:
    """Una sola implementación de "solo operadores": 403 si ``user`` no lo es.

    En ``/v1`` el dispositivo es personal (privado) y ``authenticated`` ya rechaza al
    vínculo roto o al usuario revocado (``resolver`` devuelve ``None``), así que operador
    = ``role == operator``. Una ruta que primero debe contestar 404 (para no filtrar qué
    recursos existen) llama a esto tras resolver el recurso; las demás usan
    :func:`make_require_operator`.
    """
    if user.role is not UserRole.OPERATOR:
        raise ErrorApi(
            403,
            "solo_operadores",
            "Esta acción está reservada a los usuarios operadores.",
        )


def make_require_operator(
    authenticated: Callable[..., Awaitable[Authenticated]],
) -> Callable[..., Awaitable[ResolvedUser]]:
    """La dependencia FastAPI ``require_operator``: autentica y exige operador.

    Devuelve el usuario resuelto. Úsese como ``Depends(require_operator)`` en rutas que no
    necesitan un 404 previo sobre el recurso.
    """

    async def require_operator(auth: Authenticated = Depends(authenticated)) -> ResolvedUser:
        ensure_operator(auth.user)
        return auth.user

    return require_operator
