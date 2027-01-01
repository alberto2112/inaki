"""Las carpetas de la lista de sesiones: las mismas en todos los dispositivos del usuario.

Viven en ``gateway.db`` (tablas ``carpetas`` y ``carpeta_sesiones``, en el esquema de
``sessions.py``: borrar una sesión la saca de su carpeta en la misma transacción). Lo que es de
cada dispositivo (si está plegada, cómo se dibuja, las efímeras archivadas) no llega acá.

El nombre es único por usuario: la app une por nombre las carpetas de varios servidores.

Cada cambio real avisa con ``folders.changed``, sin contenido: la app vuelve a pedir la lista,
así el orden en que llegan los avisos da igual. Un cambio que no cambia nada no avisa.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import aiosqlite

from inaki.channels.gateway.hub import EventHub
from inaki.channels.gateway.service import SessionService
from inaki.channels.gateway.sessions import INBOX_TYPE, SqliteSessions

CHANGED_EVENT = "folders.changed"


class FolderNotFoundError(Exception):
    """La carpeta no existe, se borró o es de otro usuario."""


class FolderNameTakenError(Exception):
    """El usuario ya tiene otra carpeta con ese nombre."""


class InboxNotFilableError(Exception):
    """La Bandeja no va en ninguna carpeta."""


@dataclass(frozen=True)
class Folder:
    folder_id: str
    name: str
    position: int
    sessions: tuple[str, ...] = ()

    def to_json(self) -> dict[str, Any]:
        return {
            "carpeta_id": self.folder_id,
            "nombre": self.name,
            "posicion": self.position,
            "sesiones": list(self.sessions),
        }


class SqliteFolders:
    """Las dos tablas de carpetas. Cada escritura dice si cambió algo."""

    def __init__(self, sessions: SqliteSessions) -> None:
        self._sessions = sessions

    async def _connect(self) -> aiosqlite.Connection:
        await self._sessions.ensure_schema()
        return aiosqlite.connect(self._sessions.path)

    async def list_items(self, user_id: str, allowed_agents: Iterable[str]) -> list[Folder]:
        """Las carpetas del usuario en su orden, con sus sesiones de agentes permitidos."""
        allowed = set(allowed_agents)
        async with await self._connect() as db:
            # Una sola transacción de lectura: carpetas y sesiones del mismo instante.
            await db.execute("BEGIN")
            folders = await db.execute_fetchall(
                "SELECT carpeta_id, nombre, posicion FROM carpetas WHERE usuario_id = ? "
                "ORDER BY posicion, nombre",
                (user_id,),
            )
            filed = await db.execute_fetchall(
                "SELECT c.carpeta_id, s.session_id, s.agent_id FROM carpeta_sesiones c "
                "JOIN sesiones s ON s.session_id = c.session_id AND s.usuario_id = c.usuario_id "
                "WHERE c.usuario_id = ? ORDER BY s.session_id",
                (user_id,),
            )
        inside: dict[str, list[str]] = {}
        for folder_id, session_id, agent_id in filed:
            if agent_id in allowed:
                inside.setdefault(folder_id, []).append(session_id)
        return [Folder(f[0], f[1], f[2], tuple(inside.get(f[0], ()))) for f in folders]

    async def create(self, user_id: str, folder_id: str, name: str, position: int) -> bool:
        """No hace nada si ese id o ese nombre ya existen."""
        async with await self._connect() as db:
            cur = await db.execute(
                "INSERT INTO carpetas (usuario_id, carpeta_id, nombre, posicion) "
                "VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
                (user_id, folder_id, name, position),
            )
            await db.commit()
            return cur.rowcount == 1

    async def update(
        self, user_id: str, folder_id: str, name: str | None, position: int | None
    ) -> bool:
        """Cambia lo que no sea ``None``.

        Raises:
            FolderNameTakenError: otra carpeta del usuario tiene ese nombre.
        """
        async with await self._connect() as db:
            try:
                cur = await db.execute(
                    "UPDATE carpetas SET nombre = COALESCE(?, nombre), "
                    "posicion = COALESCE(?, posicion) WHERE usuario_id = ? AND carpeta_id = ? "
                    "AND (nombre <> COALESCE(?, nombre) OR posicion <> COALESCE(?, posicion))",
                    (name, position, user_id, folder_id, name, position),
                )
            except sqlite3.IntegrityError:
                raise FolderNameTakenError(name) from None
            await db.commit()
            return cur.rowcount == 1

    async def delete(self, user_id: str, folder_id: str) -> bool:
        """La carpeta se va; sus sesiones se quedan, sin carpeta."""
        async with await self._connect() as db:
            await db.execute(
                "DELETE FROM carpeta_sesiones WHERE usuario_id = ? AND carpeta_id = ?",
                (user_id, folder_id),
            )
            cur = await db.execute(
                "DELETE FROM carpetas WHERE usuario_id = ? AND carpeta_id = ?",
                (user_id, folder_id),
            )
            await db.commit()
            return cur.rowcount == 1

    async def file(self, user_id: str, session_id: str, folder_id: str) -> bool:
        """Pone la sesión en la carpeta y la saca de la que estaba. Comprueba que las dos
        sigan existiendo en la misma sentencia: un borrado simultáneo no deja filas sueltas."""
        async with await self._connect() as db:
            cur = await db.execute(
                "INSERT INTO carpeta_sesiones (usuario_id, session_id, carpeta_id) "
                "SELECT c.usuario_id, s.session_id, c.carpeta_id FROM carpetas c "
                "JOIN sesiones s ON s.usuario_id = c.usuario_id "
                "WHERE c.usuario_id = ? AND s.session_id = ? AND c.carpeta_id = ? "
                "ON CONFLICT(usuario_id, session_id) DO UPDATE SET carpeta_id = excluded.carpeta_id "
                "WHERE carpeta_id <> excluded.carpeta_id",
                (user_id, session_id, folder_id),
            )
            await db.commit()
            return cur.rowcount == 1

    async def take_out(self, user_id: str, session_id: str) -> bool:
        async with await self._connect() as db:
            cur = await db.execute(
                "DELETE FROM carpeta_sesiones WHERE usuario_id = ? AND session_id = ?",
                (user_id, session_id),
            )
            await db.commit()
            return cur.rowcount == 1


class FolderService:
    def __init__(self, folders: SqliteFolders, sessions: SessionService, hub: EventHub) -> None:
        self._folders = folders
        self._sessions = sessions
        self._hub = hub

    async def list_items(self, user_id: str, allowed_agents: Iterable[str]) -> list[Folder]:
        return await self._folders.list_items(user_id, allowed_agents)

    async def create(
        self,
        user_id: str,
        folder_id: str,
        name: str,
        position: int,
        allowed_agents: Iterable[str],
    ) -> Folder:
        """La carpeta nueva, o la que ya hay con ese id (un reintento) o con ese nombre."""
        await self._notify(user_id, await self._folders.create(user_id, folder_id, name, position))
        items = await self._folders.list_items(user_id, allowed_agents)
        found = next((f for f in items if f.folder_id == folder_id), None) or next(
            (f for f in items if f.name == name), None
        )
        if found is None:  # se borró entre medias
            raise FolderNotFoundError(folder_id)
        return found

    async def update(
        self,
        user_id: str,
        folder_id: str,
        name: str | None,
        position: int | None,
        allowed_agents: Iterable[str],
    ) -> Folder:
        """Cambia el nombre, la posición o los dos.

        Raises:
            FolderNotFoundError, FolderNameTakenError
        """
        await self._notify(user_id, await self._folders.update(user_id, folder_id, name, position))
        return await self._get(user_id, folder_id, allowed_agents)

    async def delete(self, user_id: str, folder_id: str) -> None:
        await self._notify(user_id, await self._folders.delete(user_id, folder_id))

    async def file(self, user_id: str, session_id: str, folder_id: str | None) -> None:
        """Pone la sesión en una carpeta; ``None`` la saca de la que tenga.

        Raises:
            SessionNotFoundError, FolderNotFoundError, InboxNotFilableError
        """
        session = await self._sessions.get(user_id, session_id)
        if session.kind == INBOX_TYPE:
            raise InboxNotFilableError(session_id)
        if folder_id is None:
            await self._notify(user_id, await self._folders.take_out(user_id, session_id))
            return
        changed = await self._folders.file(user_id, session_id, folder_id)
        await self._notify(user_id, changed)
        if not changed:  # ya estaba ahí, o la carpeta no existe
            await self._get(user_id, folder_id, ())

    async def _get(self, user_id: str, folder_id: str, allowed_agents: Iterable[str]) -> Folder:
        for folder in await self._folders.list_items(user_id, allowed_agents):
            if folder.folder_id == folder_id:
                return folder
        raise FolderNotFoundError(folder_id)

    async def _notify(self, user_id: str, changed: bool) -> None:
        if changed:
            await self._hub.publish(user_id, CHANGED_EVENT, {}, True)
