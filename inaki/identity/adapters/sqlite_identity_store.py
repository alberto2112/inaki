"""
SqliteIdentityStore — usuarios, tokens de registro y vínculos en ``identity.db``.

Schema:
  usuarios — la persona. ``agentes`` es JSON (``NULL`` = todos los agentes).
  tokens   — llaves de un solo uso, guardadas SOLO por su sha256. Un índice parcial
             único garantiza a lo sumo un token pendiente por usuario.
  vinculos — PK ``(canal, id_externo)``: esta puerta es de este usuario.
             ``reetiquetado_en`` queda ``NULL`` hasta completar el reetiquetado.

Sin caché: el CLI y el daemon abren el mismo fichero, así que una revocación hecha
desde el CLI rige en la lectura siguiente del daemon. Cada operación abre su propia
conexión (WAL + ``busy_timeout``) y las que mutan en varios pasos corren en una
transacción ``BEGIN IMMEDIATE``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncIterator

import aiosqlite

from inaki.identity.domain.token import OrigenToken, TokenDeRegistro
from inaki.identity.domain.usuario import Usuario, Vinculo
from inaki.identity.settings import IdentitySettings
from inaki.kernel.domain.identity import Rol, UsuarioResuelto
from inaki.shared.errors import (
    TokenInvalidoError,
    UsuarioNoEncontradoError,
    UsuarioYaExisteError,
)

logger = logging.getLogger(__name__)

_BUSY_TIMEOUT_MS = 5000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS usuarios (
    id          TEXT PRIMARY KEY,
    nombre      TEXT NOT NULL,
    rol         TEXT NOT NULL CHECK (rol IN ('operator', 'guest')),
    agentes     TEXT,
    creado_en   TEXT NOT NULL,
    revocado_en TEXT
);
CREATE TABLE IF NOT EXISTS tokens (
    sha256        TEXT PRIMARY KEY,
    usuario_id    TEXT NOT NULL REFERENCES usuarios(id),
    origen        TEXT NOT NULL CHECK (origen IN ('invitacion', 'autoservicio')),
    creado_en     TEXT NOT NULL,
    expira        TEXT NOT NULL,
    usado_en      TEXT,
    invalidado_en TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_tokens_pendiente
ON tokens(usuario_id) WHERE usado_en IS NULL AND invalidado_en IS NULL;
CREATE TABLE IF NOT EXISTS vinculos (
    canal           TEXT NOT NULL,
    id_externo      TEXT NOT NULL,
    usuario_id      TEXT NOT NULL REFERENCES usuarios(id),
    etiqueta        TEXT NOT NULL DEFAULT '',
    creado_en       TEXT NOT NULL,
    reetiquetado_en TEXT,
    PRIMARY KEY (canal, id_externo)
);
CREATE INDEX IF NOT EXISTS idx_vinculos_usuario ON vinculos(usuario_id);
"""

# Roles con nombre en español (antes de la nota ``roles-en-ingles``). El CHECK de
# ``usuarios`` no se puede alterar en SQLite: la tabla se reconstruye.
_MIGRAR_ROLES = """
CREATE TABLE usuarios_nuevo (
    id          TEXT PRIMARY KEY,
    nombre      TEXT NOT NULL,
    rol         TEXT NOT NULL CHECK (rol IN ('operator', 'guest')),
    agentes     TEXT,
    creado_en   TEXT NOT NULL,
    revocado_en TEXT
);
INSERT INTO usuarios_nuevo (id, nombre, rol, agentes, creado_en, revocado_en)
SELECT id, nombre,
       CASE rol WHEN 'operador' THEN 'operator' WHEN 'invitado' THEN 'guest' ELSE rol END,
       agentes, creado_en, revocado_en
FROM usuarios;
DROP TABLE usuarios;
ALTER TABLE usuarios_nuevo RENAME TO usuarios;
"""


def _utc(momento: datetime) -> datetime:
    """El instante en UTC. Un datetime naive se interpreta como UTC."""
    if momento.tzinfo is None:
        momento = momento.replace(tzinfo=timezone.utc)
    return momento.astimezone(timezone.utc)


def _a_iso(momento: datetime) -> str:
    """ISO 8601 en UTC. Un datetime naive se interpreta como UTC."""
    return _utc(momento).isoformat()


def _de_iso(texto: str | None) -> datetime | None:
    return datetime.fromisoformat(texto) if texto else None


def _usuario_de_fila(fila: aiosqlite.Row) -> Usuario:
    agentes = json.loads(fila["agentes"]) if fila["agentes"] is not None else None
    return Usuario(
        id=fila["id"],
        nombre=fila["nombre"],
        rol=Rol(fila["rol"]),
        agentes=frozenset(agentes) if agentes is not None else None,
        creado_en=_de_iso(fila["creado_en"]),
        revocado_en=_de_iso(fila["revocado_en"]),
    )


def _vinculo_de_fila(fila: aiosqlite.Row) -> Vinculo:
    return Vinculo(
        canal=fila["canal"],
        id_externo=fila["id_externo"],
        usuario_id=fila["usuario_id"],
        etiqueta=fila["etiqueta"],
        creado_en=_de_iso(fila["creado_en"]),
        reetiquetado_en=_de_iso(fila["reetiquetado_en"]),
    )


class SqliteIdentityStore:
    """Implementa ``IIdentityStore`` sobre SQLite."""

    busy_timeout_ms = _BUSY_TIMEOUT_MS

    def __init__(self, settings: IdentitySettings) -> None:
        self._db_path = Path(settings.db_filename)
        self._schema_listo = False
        self._inicializando = asyncio.Lock()

    def _asegurar_fichero_600(self) -> None:
        """Crea ``identity.db`` con permisos 600 o los corrige si ya existía.

        Guarda hashes de tokens de pocos bits (recuperables por fuerza bruta mientras
        estén vigentes): misma convención 600 que las credenciales. SQLite crea el
        ``-wal`` y el ``-shm`` con los permisos del fichero principal.
        """
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(self._db_path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(descriptor)
        os.chmod(self._db_path, 0o600)

    def _conectar(self) -> aiosqlite.Connection:
        # isolation_level=None: las transacciones las abrimos a mano (BEGIN IMMEDIATE).
        return aiosqlite.connect(
            self._db_path, timeout=_BUSY_TIMEOUT_MS / 1000, isolation_level=None
        )

    async def _inicializar(self) -> None:
        """Permisos, WAL y esquema: UNA vez y en serie.

        Pasar a WAL y crear el esquema piden un lock exclusivo que no siempre espera el
        ``busy_timeout``: con canjes concurrentes en la primera apertura, una conexión
        se encontraba ``database is locked``. ``journal_mode=WAL`` es persistente en el
        fichero, así que alcanza con fijarlo acá.
        """
        async with self._inicializando:
            if self._schema_listo:
                return
            self._asegurar_fichero_600()
            async with self._conectar() as conn:
                await conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
                await conn.execute("PRAGMA journal_mode=WAL")
                await conn.executescript(_SCHEMA)
                await self._migrar_roles(conn)
            self._schema_listo = True

    async def _migrar_roles(self, conn: aiosqlite.Connection) -> None:
        """Reescribe ``operador``/``invitado`` a ``operator``/``guest``. Idempotente.

        Corre con ``foreign_keys`` apagado (default de la conexión): ``tokens`` y
        ``vinculos`` referencian ``usuarios`` por nombre y siguen válidas tras el rename.
        """
        async with conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'usuarios'"
        ) as cursor:
            fila = await cursor.fetchone()
        if fila is None or "'operador'" not in fila[0]:
            return
        await conn.execute("BEGIN IMMEDIATE")
        try:
            for sentencia in filter(str.strip, _MIGRAR_ROLES.split(";")):
                await conn.execute(sentencia)
        except BaseException:
            await conn.execute("ROLLBACK")
            raise
        await conn.execute("COMMIT")
        logger.info("identity.db: roles migrados a operator/guest")

    @asynccontextmanager
    async def _conn(self) -> AsyncIterator[aiosqlite.Connection]:
        if not self._schema_listo:
            await self._inicializar()
        async with self._conectar() as conn:
            conn.row_factory = aiosqlite.Row
            await conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
            await conn.execute("PRAGMA foreign_keys=ON")
            yield conn

    @asynccontextmanager
    async def _transaccion(self) -> AsyncIterator[aiosqlite.Connection]:
        """``BEGIN IMMEDIATE`` … ``COMMIT``; cualquier excepción hace ``ROLLBACK``."""
        async with self._conn() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                await conn.execute("ROLLBACK")
                raise
            await conn.execute("COMMIT")

    # ── usuarios ────────────────────────────────────────────────────────────

    async def crear_usuario(self, usuario: Usuario) -> None:
        creado = usuario.creado_en or datetime.now(timezone.utc)
        agentes = json.dumps(sorted(usuario.agentes)) if usuario.agentes is not None else None
        async with self._conn() as conn:
            try:
                await conn.execute(
                    "INSERT INTO usuarios (id, nombre, rol, agentes, creado_en) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (usuario.id, usuario.nombre, usuario.rol.value, agentes, _a_iso(creado)),
                )
            except sqlite3.IntegrityError as exc:
                raise UsuarioYaExisteError(f"Ya existe el usuario '{usuario.id}'.") from exc

    async def obtener_usuario(self, usuario_id: str) -> Usuario | None:
        async with self._conn() as conn:
            cursor = await conn.execute("SELECT * FROM usuarios WHERE id = ?", (usuario_id,))
            fila = await cursor.fetchone()
        return _usuario_de_fila(fila) if fila else None

    async def listar_usuarios(self) -> list[Usuario]:
        async with self._conn() as conn:
            cursor = await conn.execute("SELECT * FROM usuarios ORDER BY id")
            filas = await cursor.fetchall()
        return [_usuario_de_fila(f) for f in filas]

    async def revocar_usuario(self, usuario_id: str, ahora: datetime) -> None:
        async with self._conn() as conn:
            cursor = await conn.execute(
                "UPDATE usuarios SET revocado_en = COALESCE(revocado_en, ?) WHERE id = ?",
                (_a_iso(ahora), usuario_id),
            )
            if cursor.rowcount == 0:
                raise UsuarioNoEncontradoError(f"No existe el usuario '{usuario_id}'.")

    async def borrar_usuario(self, usuario_id: str) -> None:
        async with self._transaccion() as conn:
            await conn.execute("DELETE FROM tokens WHERE usuario_id = ?", (usuario_id,))
            await conn.execute("DELETE FROM vinculos WHERE usuario_id = ?", (usuario_id,))
            cursor = await conn.execute("DELETE FROM usuarios WHERE id = ?", (usuario_id,))
            if cursor.rowcount == 0:
                raise UsuarioNoEncontradoError(f"No existe el usuario '{usuario_id}'.")

    async def _actualizar_usuario(self, usuario_id: str, campo: str, valor: object) -> None:
        """``UPDATE usuarios SET <campo>``; ``campo`` es siempre una constante interna."""
        async with self._conn() as conn:
            cursor = await conn.execute(
                f"UPDATE usuarios SET {campo} = ? WHERE id = ?", (valor, usuario_id)
            )
            if cursor.rowcount == 0:
                raise UsuarioNoEncontradoError(f"No existe el usuario '{usuario_id}'.")

    async def renombrar_usuario(self, usuario_id: str, nombre: str) -> None:
        await self._actualizar_usuario(usuario_id, "nombre", nombre)

    async def cambiar_rol(self, usuario_id: str, rol: Rol) -> None:
        await self._actualizar_usuario(usuario_id, "rol", Rol(rol).value)

    async def fijar_agentes(self, usuario_id: str, agentes: frozenset[str] | None) -> None:
        valor = json.dumps(sorted(agentes)) if agentes is not None else None
        await self._actualizar_usuario(usuario_id, "agentes", valor)

    async def contar_operadores_activos(self) -> int:
        async with self._conn() as conn:
            cursor = await conn.execute(
                "SELECT COUNT(*) AS n FROM usuarios WHERE rol = ? AND revocado_en IS NULL",
                (Rol.OPERATOR.value,),
            )
            fila = await cursor.fetchone()
        return int(fila["n"]) if fila else 0

    # ── tokens ──────────────────────────────────────────────────────────────

    async def emitir_token(self, token: TokenDeRegistro) -> None:
        async with self._transaccion() as conn:
            cursor = await conn.execute("SELECT 1 FROM usuarios WHERE id = ?", (token.usuario_id,))
            if await cursor.fetchone() is None:
                raise UsuarioNoEncontradoError(f"No existe el usuario '{token.usuario_id}'.")
            await conn.execute(
                "UPDATE tokens SET invalidado_en = ? "
                "WHERE usuario_id = ? AND usado_en IS NULL AND invalidado_en IS NULL",
                (_a_iso(token.creado_en), token.usuario_id),
            )
            await conn.execute(
                "INSERT INTO tokens (sha256, usuario_id, origen, creado_en, expira) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    token.sha256,
                    token.usuario_id,
                    OrigenToken(token.origen).value,
                    _a_iso(token.creado_en),
                    _a_iso(token.expira),
                ),
            )

    async def invalidar_token(self, sha256: str, ahora: datetime) -> None:
        async with self._conn() as conn:
            await conn.execute(
                "UPDATE tokens SET invalidado_en = ? "
                "WHERE sha256 = ? AND usado_en IS NULL AND invalidado_en IS NULL",
                (_a_iso(ahora), sha256),
            )

    async def canjear_atomico(
        self, sha256: str, canal: str, id_externo: str, etiqueta: str, ahora: datetime
    ) -> tuple[Usuario, Vinculo]:
        async with self._transaccion() as conn:
            cursor = await conn.execute(
                "SELECT t.usado_en, t.invalidado_en, t.expira, u.* FROM tokens t "
                "JOIN usuarios u ON u.id = t.usuario_id WHERE t.sha256 = ?",
                (sha256,),
            )
            fila = await cursor.fetchone()
            if (
                fila is None
                or fila["usado_en"] is not None
                or fila["invalidado_en"] is not None
                or fila["revocado_en"] is not None
                or _utc(datetime.fromisoformat(fila["expira"])) <= _utc(ahora)
            ):
                raise TokenInvalidoError("Token inválido o vencido.")
            cursor = await conn.execute(
                "SELECT 1 FROM vinculos WHERE canal = ? AND id_externo = ?", (canal, id_externo)
            )
            if await cursor.fetchone() is not None:
                raise TokenInvalidoError("Esa puerta ya está vinculada a un usuario.")
            await conn.execute(
                "UPDATE tokens SET usado_en = ? WHERE sha256 = ?", (_a_iso(ahora), sha256)
            )
            await conn.execute(
                "INSERT INTO vinculos (canal, id_externo, usuario_id, etiqueta, creado_en) "
                "VALUES (?, ?, ?, ?, ?)",
                (canal, id_externo, fila["id"], etiqueta, _a_iso(ahora)),
            )
            usuario = _usuario_de_fila(fila)
        vinculo = Vinculo(
            canal=canal,
            id_externo=id_externo,
            usuario_id=usuario.id,
            etiqueta=etiqueta,
            creado_en=ahora,
        )
        return usuario, vinculo

    # ── vínculos ────────────────────────────────────────────────────────────

    async def resolver(self, canal: str, id_externo: str) -> UsuarioResuelto | None:
        async with self._conn() as conn:
            cursor = await conn.execute(
                "SELECT u.* FROM vinculos v JOIN usuarios u ON u.id = v.usuario_id "
                "WHERE v.canal = ? AND v.id_externo = ? AND u.revocado_en IS NULL",
                (canal, id_externo),
            )
            fila = await cursor.fetchone()
        if fila is None:
            return None
        usuario = _usuario_de_fila(fila)
        return UsuarioResuelto(
            usuario_id=usuario.id,
            nombre=usuario.nombre,
            rol=usuario.rol,
            agentes=tuple(sorted(usuario.agentes)) if usuario.agentes is not None else None,
        )

    async def listar_vinculos(self, usuario_id: str) -> list[Vinculo]:
        async with self._conn() as conn:
            cursor = await conn.execute(
                "SELECT * FROM vinculos WHERE usuario_id = ? ORDER BY creado_en, canal, id_externo",
                (usuario_id,),
            )
            filas = await cursor.fetchall()
        return [_vinculo_de_fila(f) for f in filas]

    async def marcar_reetiquetado(self, canal: str, id_externo: str, ahora: datetime) -> None:
        async with self._conn() as conn:
            await conn.execute(
                "UPDATE vinculos SET reetiquetado_en = ? WHERE canal = ? AND id_externo = ?",
                (_a_iso(ahora), canal, id_externo),
            )

    async def desvincular(self, canal: str, id_externo: str) -> bool:
        async with self._conn() as conn:
            cursor = await conn.execute(
                "DELETE FROM vinculos WHERE canal = ? AND id_externo = ?", (canal, id_externo)
            )
            return cursor.rowcount > 0

    async def listar_pendientes_reetiquetado(self) -> list[Vinculo]:
        """Vínculos con ``reetiquetado_en`` NULL de usuarios no revocados."""
        async with self._conn() as conn:
            cursor = await conn.execute(
                "SELECT v.* FROM vinculos v JOIN usuarios u ON u.id = v.usuario_id "
                "WHERE v.reetiquetado_en IS NULL AND u.revocado_en IS NULL "
                "ORDER BY v.creado_en, v.canal, v.id_externo"
            )
            filas = await cursor.fetchall()
        return [_vinculo_de_fila(f) for f in filas]
