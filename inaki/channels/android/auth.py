"""Autenticación de dispositivo: ``Authorization: Bearer <token>`` → dispositivo → usuario.

El token de dispositivo se guarda como sha256; el dueño sale de la compuerta de
identidad (``("android", device_id)``). Sin vínculo (``unlink``) o con el usuario
revocado, el token deja de servir en la petición siguiente.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass

from inaki.channels.android.store import Dispositivo, SqliteDispositivos
from inaki.kernel.domain.identity import UsuarioResuelto
from inaki.kernel.ports.identity_port import IIdentityGate

CANAL = "android"


class NoAutenticadoError(Exception):
    """Token ausente, desconocido o sin vínculo vigente. Responde 401."""


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def generar_token_dispositivo() -> str:
    return secrets.token_urlsafe(32)


def generar_device_id() -> str:
    return secrets.token_hex(8)


def extraer_bearer(cabecera: str | None) -> str | None:
    """El token de ``Authorization: Bearer <token>``, o ``None`` si no hay uno usable."""
    if not cabecera:
        return None
    esquema, _, valor = cabecera.partition(" ")
    valor = valor.strip()
    if esquema.lower() != "bearer" or not valor:
        return None
    return valor


@dataclass(frozen=True)
class Autenticado:
    dispositivo: Dispositivo
    usuario: UsuarioResuelto


class Autenticador:
    def __init__(self, store: SqliteDispositivos, identity_gate: IIdentityGate) -> None:
        self._store = store
        self._gate = identity_gate

    async def autenticar(self, cabecera: str | None) -> Autenticado:
        token = extraer_bearer(cabecera)
        if token is None:
            raise NoAutenticadoError("Falta el token de dispositivo (Authorization: Bearer).")
        digest = hash_token(token)
        dispositivo = await self._store.buscar_por_hash(digest)
        if dispositivo is None or not hmac.compare_digest(dispositivo.token_sha256, digest):
            raise NoAutenticadoError("Token de dispositivo desconocido.")
        usuario = await self._gate.resolver(CANAL, dispositivo.device_id)
        if usuario is None:
            # Desvincular y revocar no tienen vuelta atrás: la fila se purga para que el
            # token no reviva si alguien re-vincula a mano el mismo ``device_id``.
            await self._store.borrar(dispositivo.device_id)
            raise NoAutenticadoError("El dispositivo ya no está vinculado a un usuario.")
        await self._store.tocar(dispositivo.device_id)
        return Autenticado(dispositivo=dispositivo, usuario=usuario)
