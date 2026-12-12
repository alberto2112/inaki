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

from inaki.identity.domain.token import TokenOrigin, RegistrationToken
from inaki.identity.domain.user import User, Link
from inaki.identity.settings import IdentitySettings
from inaki.kernel.domain.identity import UserRole, ResolvedUser
from inaki.shared.errors import (
    InvalidTokenError,
    UserNotFoundError,
    UserAlreadyExistsError,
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
_MIGRATE_ROLES = """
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


def _utc(moment: datetime) -> datetime:
    """El instante en UTC. Un datetime naive se interpreta como UTC."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _a_iso(moment: datetime) -> str:
    """ISO 8601 en UTC. Un datetime naive se interpreta como UTC."""
    return _utc(moment).isoformat()


def _from_iso(text: str | None) -> datetime | None:
    return datetime.fromisoformat(text) if text else None


def _user_from_row(row: aiosqlite.Row) -> User:
    agents = json.loads(row["agentes"]) if row["agentes"] is not None else None
    return User(
        id=row["id"],
        name=row["nombre"],
        role=UserRole(row["rol"]),
        agents=frozenset(agents) if agents is not None else None,
        created_at=_from_iso(row["creado_en"]),
        revoked_at=_from_iso(row["revocado_en"]),
    )


def _link_from_row(row: aiosqlite.Row) -> Link:
    return Link(
        channel=row["canal"],
        external_id=row["id_externo"],
        user_id=row["usuario_id"],
        label=row["etiqueta"],
        created_at=_from_iso(row["creado_en"]),
        relabeled_at=_from_iso(row["reetiquetado_en"]),
    )


class SqliteIdentityStore:
    """Implementa ``IIdentityStore`` sobre SQLite."""

    busy_timeout_ms = _BUSY_TIMEOUT_MS

    def __init__(self, settings: IdentitySettings) -> None:
        self._db_path = Path(settings.db_filename)
        self._schema_ready = False
        self._initializing = asyncio.Lock()

    def _ensure_file_600(self) -> None:
        """Crea ``identity.db`` con permisos 600 o los corrige si ya existía.

        Guarda hashes de tokens de pocos bits (recuperables por fuerza bruta mientras
        estén vigentes): misma convención 600 que las credenciales. SQLite crea el
        ``-wal`` y el ``-shm`` con los permisos del fichero principal.
        """
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(self._db_path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(descriptor)
        os.chmod(self._db_path, 0o600)

    def _connect(self) -> aiosqlite.Connection:
        # isolation_level=None: las transacciones las abrimos a mano (BEGIN IMMEDIATE).
        return aiosqlite.connect(
            self._db_path, timeout=_BUSY_TIMEOUT_MS / 1000, isolation_level=None
        )

    async def _initialize(self) -> None:
        """Permisos, WAL y esquema: UNA vez y en serie.

        Pasar a WAL y crear el esquema piden un lock exclusivo que no siempre espera el
        ``busy_timeout``: con canjes concurrentes en la primera apertura, una conexión
        se encontraba ``database is locked``. ``journal_mode=WAL`` es persistente en el
        fichero, así que alcanza con fijarlo acá.
        """
        async with self._initializing:
            if self._schema_ready:
                return
            self._ensure_file_600()
            async with self._connect() as conn:
                await conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
                await conn.execute("PRAGMA journal_mode=WAL")
                await conn.executescript(_SCHEMA)
                await self._migrate_roles(conn)
            self._schema_ready = True

    async def _migrate_roles(self, conn: aiosqlite.Connection) -> None:
        """Reescribe ``operador``/``invitado`` a ``operator``/``guest``. Idempotente.

        Corre con ``foreign_keys`` apagado (default de la conexión): ``tokens`` y
        ``vinculos`` referencian ``usuarios`` por nombre y siguen válidas tras el rename.
        """
        async with conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'usuarios'"
        ) as cursor:
            row = await cursor.fetchone()
        if row is None or "'operador'" not in row[0]:
            return
        await conn.execute("BEGIN IMMEDIATE")
        try:
            for statement in filter(str.strip, _MIGRATE_ROLES.split(";")):
                await conn.execute(statement)
        except BaseException:
            await conn.execute("ROLLBACK")
            raise
        await conn.execute("COMMIT")
        logger.info("identity.db: roles migrados a operator/guest")

    @asynccontextmanager
    async def _conn(self) -> AsyncIterator[aiosqlite.Connection]:
        if not self._schema_ready:
            await self._initialize()
        async with self._connect() as conn:
            conn.row_factory = aiosqlite.Row
            await conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
            await conn.execute("PRAGMA foreign_keys=ON")
            yield conn

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[aiosqlite.Connection]:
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

    async def create_user(self, user: User) -> None:
        created = user.created_at or datetime.now(timezone.utc)
        agents = json.dumps(sorted(user.agents)) if user.agents is not None else None
        async with self._conn() as conn:
            try:
                await conn.execute(
                    "INSERT INTO usuarios (id, nombre, rol, agentes, creado_en) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (user.id, user.name, user.role.value, agents, _a_iso(created)),
                )
            except sqlite3.IntegrityError as exc:
                raise UserAlreadyExistsError(f"Ya existe el usuario '{user.id}'.") from exc

    async def get_user(self, user_id: str) -> User | None:
        async with self._conn() as conn:
            cursor = await conn.execute("SELECT * FROM usuarios WHERE id = ?", (user_id,))
            row = await cursor.fetchone()
        return _user_from_row(row) if row else None

    async def list_users(self) -> list[User]:
        async with self._conn() as conn:
            cursor = await conn.execute("SELECT * FROM usuarios ORDER BY id")
            rows = await cursor.fetchall()
        return [_user_from_row(f) for f in rows]

    async def revoke_user(self, user_id: str, now_ts: datetime) -> None:
        async with self._conn() as conn:
            cursor = await conn.execute(
                "UPDATE usuarios SET revocado_en = COALESCE(revocado_en, ?) WHERE id = ?",
                (_a_iso(now_ts), user_id),
            )
            if cursor.rowcount == 0:
                raise UserNotFoundError(f"No existe el usuario '{user_id}'.")

    async def delete_user(self, user_id: str) -> None:
        async with self._transaction() as conn:
            await conn.execute("DELETE FROM tokens WHERE usuario_id = ?", (user_id,))
            await conn.execute("DELETE FROM vinculos WHERE usuario_id = ?", (user_id,))
            cursor = await conn.execute("DELETE FROM usuarios WHERE id = ?", (user_id,))
            if cursor.rowcount == 0:
                raise UserNotFoundError(f"No existe el usuario '{user_id}'.")

    async def _update_user(self, user_id: str, field: str, value: object) -> None:
        """``UPDATE usuarios SET <campo>``; ``campo`` es siempre una constante interna."""
        async with self._conn() as conn:
            cursor = await conn.execute(
                f"UPDATE usuarios SET {field} = ? WHERE id = ?", (value, user_id)
            )
            if cursor.rowcount == 0:
                raise UserNotFoundError(f"No existe el usuario '{user_id}'.")

    async def rename_user(self, user_id: str, name: str) -> None:
        await self._update_user(user_id, "nombre", name)

    async def change_role(self, user_id: str, role: UserRole) -> None:
        await self._update_user(user_id, "rol", UserRole(role).value)

    async def set_agents(self, user_id: str, agents: frozenset[str] | None) -> None:
        value = json.dumps(sorted(agents)) if agents is not None else None
        await self._update_user(user_id, "agentes", value)

    async def count_active_operators(self) -> int:
        async with self._conn() as conn:
            cursor = await conn.execute(
                "SELECT COUNT(*) AS n FROM usuarios WHERE rol = ? AND revocado_en IS NULL",
                (UserRole.OPERATOR.value,),
            )
            row = await cursor.fetchone()
        return int(row["n"]) if row else 0

    # ── tokens ──────────────────────────────────────────────────────────────

    async def issue_token(self, token: RegistrationToken) -> None:
        async with self._transaction() as conn:
            cursor = await conn.execute("SELECT 1 FROM usuarios WHERE id = ?", (token.user_id,))
            if await cursor.fetchone() is None:
                raise UserNotFoundError(f"No existe el usuario '{token.user_id}'.")
            await conn.execute(
                "UPDATE tokens SET invalidado_en = ? "
                "WHERE usuario_id = ? AND usado_en IS NULL AND invalidado_en IS NULL",
                (_a_iso(token.created_at), token.user_id),
            )
            await conn.execute(
                "INSERT INTO tokens (sha256, usuario_id, origen, creado_en, expira) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    token.sha256,
                    token.user_id,
                    TokenOrigin(token.source).value,
                    _a_iso(token.created_at),
                    _a_iso(token.expires),
                ),
            )

    async def invalidate_token(self, sha256: str, now_ts: datetime) -> None:
        async with self._conn() as conn:
            await conn.execute(
                "UPDATE tokens SET invalidado_en = ? "
                "WHERE sha256 = ? AND usado_en IS NULL AND invalidado_en IS NULL",
                (_a_iso(now_ts), sha256),
            )

    async def redeem_atomic(
        self, sha256: str, channel: str, external_id: str, label: str, now_ts: datetime
    ) -> tuple[User, Link]:
        async with self._transaction() as conn:
            cursor = await conn.execute(
                "SELECT t.usado_en, t.invalidado_en, t.expira, u.* FROM tokens t "
                "JOIN usuarios u ON u.id = t.usuario_id WHERE t.sha256 = ?",
                (sha256,),
            )
            row = await cursor.fetchone()
            if (
                row is None
                or row["usado_en"] is not None
                or row["invalidado_en"] is not None
                or row["revocado_en"] is not None
                or _utc(datetime.fromisoformat(row["expira"])) <= _utc(now_ts)
            ):
                raise InvalidTokenError("Token inválido o vencido.")
            cursor = await conn.execute(
                "SELECT 1 FROM vinculos WHERE canal = ? AND id_externo = ?", (channel, external_id)
            )
            if await cursor.fetchone() is not None:
                raise InvalidTokenError("Esa puerta ya está vinculada a un usuario.")
            await conn.execute(
                "UPDATE tokens SET usado_en = ? WHERE sha256 = ?", (_a_iso(now_ts), sha256)
            )
            await conn.execute(
                "INSERT INTO vinculos (canal, id_externo, usuario_id, etiqueta, creado_en) "
                "VALUES (?, ?, ?, ?, ?)",
                (channel, external_id, row["id"], label, _a_iso(now_ts)),
            )
            user = _user_from_row(row)
        link = Link(
            channel=channel,
            external_id=external_id,
            user_id=user.id,
            label=label,
            created_at=now_ts,
        )
        return user, link

    # ── vínculos ────────────────────────────────────────────────────────────

    async def resolver(self, channel: str, external_id: str) -> ResolvedUser | None:
        async with self._conn() as conn:
            cursor = await conn.execute(
                "SELECT u.* FROM vinculos v JOIN usuarios u ON u.id = v.usuario_id "
                "WHERE v.canal = ? AND v.id_externo = ? AND u.revocado_en IS NULL",
                (channel, external_id),
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        user = _user_from_row(row)
        return ResolvedUser(
            user_id=user.id,
            name=user.name,
            role=user.role,
            agents=tuple(sorted(user.agents)) if user.agents is not None else None,
        )

    async def list_links(self, user_id: str) -> list[Link]:
        async with self._conn() as conn:
            cursor = await conn.execute(
                "SELECT * FROM vinculos WHERE usuario_id = ? ORDER BY creado_en, canal, id_externo",
                (user_id,),
            )
            rows = await cursor.fetchall()
        return [_link_from_row(f) for f in rows]

    async def mark_relabeled(self, channel: str, external_id: str, now_ts: datetime) -> None:
        async with self._conn() as conn:
            await conn.execute(
                "UPDATE vinculos SET reetiquetado_en = ? WHERE canal = ? AND id_externo = ?",
                (_a_iso(now_ts), channel, external_id),
            )

    async def unlink(self, channel: str, external_id: str) -> bool:
        async with self._conn() as conn:
            cursor = await conn.execute(
                "DELETE FROM vinculos WHERE canal = ? AND id_externo = ?", (channel, external_id)
            )
            return cursor.rowcount > 0

    async def list_pending_relabel(self) -> list[Link]:
        """Vínculos con ``reetiquetado_en`` NULL de usuarios no revocados."""
        async with self._conn() as conn:
            cursor = await conn.execute(
                "SELECT v.* FROM vinculos v JOIN usuarios u ON u.id = v.usuario_id "
                "WHERE v.reetiquetado_en IS NULL AND u.revocado_en IS NULL "
                "ORDER BY v.creado_en, v.canal, v.id_externo"
            )
            rows = await cursor.fetchall()
        return [_link_from_row(f) for f in rows]
