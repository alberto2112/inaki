"""``gateway.db``: sesiones, eventos durables y cursores de leído.

Mismo estilo que ``dispositivos``: esquema perezoso, una conexión por operación y
tiempos en UTC. Solo hay sesiones PERSISTENTES y la Bandeja; las efímeras no existen
en el servidor. ``eventos`` guarda únicamente lo durable (lo transitorio nunca toca el
disco) y ``meta.purged_until`` recuerda hasta qué ``seq`` llegó la última purga, para
saber si un ``Last-Event-ID`` quedó fuera de lo que la retención conserva.
"""

from __future__ import annotations

import json
import logging
import secrets
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NamedTuple

import aiosqlite

logger = logging.getLogger(__name__)

PERSISTENT_TYPE = "persistente"
INBOX_TYPE = "bandeja"

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS sesiones (
        session_id  TEXT PRIMARY KEY,
        usuario_id  TEXT NOT NULL,
        agent_id    TEXT NOT NULL,
        tipo        TEXT NOT NULL CHECK (tipo IN ('persistente', 'bandeja')),
        titulo      TEXT,
        creada      TEXT NOT NULL,
        actualizada TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_sesiones_usuario ON sesiones(usuario_id, actualizada)",
    # Una Bandeja por (usuario, agente): el índice cierra la carrera de dos creaciones.
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_bandeja ON sesiones(usuario_id, agent_id) "
    "WHERE tipo = 'bandeja'",
    """
    CREATE TABLE IF NOT EXISTS eventos (
        seq        INTEGER PRIMARY KEY AUTOINCREMENT,
        usuario_id TEXT NOT NULL,
        tipo       TEXT NOT NULL,
        payload    TEXT NOT NULL,
        creado     TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_eventos_usuario ON eventos(usuario_id, seq)",
    "CREATE INDEX IF NOT EXISTS ix_eventos_creado ON eventos(creado)",
    """
    CREATE TABLE IF NOT EXISTS leidos (
        usuario_id TEXT NOT NULL,
        session_id TEXT NOT NULL,
        ultimo_seq INTEGER NOT NULL,
        PRIMARY KEY (usuario_id, session_id)
    )
    """,
    # Sesiones que el usuario marcó a mano como no leídas: cuentan al menos 1.
    """
    CREATE TABLE IF NOT EXISTS marcas_no_leido (
        usuario_id TEXT NOT NULL,
        session_id TEXT NOT NULL,
        PRIMARY KEY (usuario_id, session_id)
    )
    """,
    # HEREDADA: las instrucciones viven en ``history.db`` (``instructions.py``). Solo guarda
    # filas anteriores que aún no se pasaron; nada nuevo se escribe acá.
    """
    CREATE TABLE IF NOT EXISTS instrucciones_sesion (
        session_id TEXT PRIMARY KEY,
        usuario_id TEXT NOT NULL,
        texto      TEXT NOT NULL
    )
    """,
    # Las carpetas de la lista de sesiones (``folders.py``).
    """
    CREATE TABLE IF NOT EXISTS carpetas (
        usuario_id TEXT NOT NULL,
        carpeta_id TEXT NOT NULL,
        nombre     TEXT NOT NULL,
        posicion   INTEGER NOT NULL,
        PRIMARY KEY (usuario_id, carpeta_id),
        UNIQUE (usuario_id, nombre)
    )
    """,
    # Una sesión está en una carpeta como máximo.
    """
    CREATE TABLE IF NOT EXISTS carpeta_sesiones (
        usuario_id TEXT NOT NULL,
        session_id TEXT NOT NULL,
        carpeta_id TEXT NOT NULL,
        PRIMARY KEY (usuario_id, session_id)
    )
    """,
    # Con qué dispositivos trabaja cada sesión (``turn_devices.py``): ``elegidos`` es JSON.
    """
    CREATE TABLE IF NOT EXISTS dispositivos_sesion (
        session_id TEXT PRIMARY KEY,
        ultimo     TEXT,
        elegidos   TEXT NOT NULL DEFAULT '[]'
    )
    """,
    "CREATE TABLE IF NOT EXISTS meta (clave TEXT PRIMARY KEY, valor INTEGER NOT NULL)",
)


@dataclass(frozen=True)
class Session:
    session_id: str
    user_id: str
    agent_id: str
    kind: str
    title: str | None
    created: datetime
    updated: datetime


@dataclass(frozen=True)
class Event:
    seq: int
    user_id: str
    kind: str
    payload: dict[str, Any]
    created: datetime


class LegacyInstructions(NamedTuple):
    session_id: str
    agent_id: str
    text: str


def generate_session_id() -> str:
    """Id ordenable por tiempo e impredecible: ms desde epoch en hex + 64 bits al azar."""
    return f"{int(time.time() * 1000):012x}{secrets.token_hex(8)}"


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _session(row: Any) -> Session:
    return Session(
        session_id=row[0],
        user_id=row[1],
        agent_id=row[2],
        kind=row[3],
        title=row[4],
        created=datetime.fromisoformat(row[5]),
        updated=datetime.fromisoformat(row[6]),
    )


_SESSION_COLS = "session_id, usuario_id, agent_id, tipo, titulo, creada, actualizada"


class SqliteSessions:
    def __init__(self, db_path: str | Path) -> None:
        self._db_path = str(Path(db_path).expanduser())
        self._schema_ready = False

    @property
    def path(self) -> str:
        return self._db_path

    def _connect(self) -> aiosqlite.Connection:
        Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        return aiosqlite.connect(self._db_path)

    async def ensure_schema(self) -> None:
        if self._schema_ready:
            return
        async with self._connect() as db:
            for statement in _SCHEMA:
                await db.execute(statement)
            await db.commit()
        self._schema_ready = True

    # --- sesiones -----------------------------------------------------------------

    async def create(
        self,
        user_id: str,
        agent_id: str,
        kind: str,
        title: str | None,
        now_ts: datetime,
        session_id: str | None = None,
    ) -> Session:
        await self.ensure_schema()
        sid = session_id or generate_session_id()
        async with self._connect() as db:
            await db.execute(
                f"INSERT INTO sesiones ({_SESSION_COLS}) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (sid, user_id, agent_id, kind, title, _iso(now_ts), _iso(now_ts)),
            )
            await db.commit()
        return Session(sid, user_id, agent_id, kind, title, now_ts, now_ts)

    async def ensure_inbox(
        self, user_id: str, agent_id: str, now_ts: datetime
    ) -> tuple[Session, bool]:
        """La Bandeja de ``(usuario, agente)`` y si esta llamada la CREÓ."""
        await self.ensure_schema()
        sid = generate_session_id()
        async with self._connect() as db:
            cur = await db.execute(
                f"INSERT OR IGNORE INTO sesiones ({_SESSION_COLS}) "
                "VALUES (?, ?, ?, 'bandeja', 'Bandeja', ?, ?)",
                (sid, user_id, agent_id, _iso(now_ts), _iso(now_ts)),
            )
            created = cur.rowcount == 1
            await db.commit()
            async with db.execute(
                f"SELECT {_SESSION_COLS} FROM sesiones "
                "WHERE usuario_id = ? AND agent_id = ? AND tipo = 'bandeja'",
                (user_id, agent_id),
            ) as cur2:
                row = await cur2.fetchone()
        assert row is not None  # recién insertada o preexistente
        return _session(row), created

    async def get(self, user_id: str, session_id: str) -> Session | None:
        """La sesión SOLO si es de ese usuario: la ajena es indistinguible de la inexistente."""
        await self.ensure_schema()
        async with self._connect() as db:
            async with db.execute(
                f"SELECT {_SESSION_COLS} FROM sesiones WHERE usuario_id = ? AND session_id = ?",
                (user_id, session_id),
            ) as cur:
                row = await cur.fetchone()
        return _session(row) if row else None

    async def get_by_id(self, session_id: str) -> Session | None:
        """La sesión por su id SIN mirar de quién es (``session_id`` es único en la tabla).

        Solo para el camino proactivo, que llega con la ``session_id`` pelada (``bg-N``):
        el llamador decide después si el dueño y el agente corresponden.
        """
        await self.ensure_schema()
        async with self._connect() as db:
            async with db.execute(
                f"SELECT {_SESSION_COLS} FROM sesiones WHERE session_id = ?", (session_id,)
            ) as cur:
                row = await cur.fetchone()
        return _session(row) if row else None

    async def touch(self, user_id: str, session_id: str, now_ts: datetime) -> None:
        """Marca ``actualizada`` = ``ahora`` (nunca retrocede): ordena la lista de sesiones."""
        await self.ensure_schema()
        async with self._connect() as db:
            await db.execute(
                "UPDATE sesiones SET actualizada = ? "
                "WHERE usuario_id = ? AND session_id = ? AND actualizada < ?",
                (_iso(now_ts), user_id, session_id, _iso(now_ts)),
            )
            await db.commit()

    async def list_items(self, user_id: str) -> list[Session]:
        await self.ensure_schema()
        async with self._connect() as db:
            async with db.execute(
                f"SELECT {_SESSION_COLS} FROM sesiones WHERE usuario_id = ? "
                "ORDER BY actualizada DESC, session_id DESC",
                (user_id,),
            ) as cur:
                rows = await cur.fetchall()
        return [_session(f) for f in rows]

    async def list_all(self, user_id: str | None = None) -> list[Session]:
        """Las sesiones de TODOS los usuarios (o las de uno), la más reciente primero.

        Solo para el operador de la máquina (``inaki sessions``): la API usa ``list_items``.
        """
        if user_id is not None:
            return await self.list_items(user_id)
        await self.ensure_schema()
        async with self._connect() as db:
            async with db.execute(
                f"SELECT {_SESSION_COLS} FROM sesiones ORDER BY actualizada DESC, session_id DESC"
            ) as cur:
                rows = await cur.fetchall()
        return [_session(f) for f in rows]

    async def find_by_prefix(self, prefix: str) -> list[Session]:
        """Las sesiones de cualquier usuario cuyo id empieza por ``prefix`` (solo operador)."""
        await self.ensure_schema()
        async with self._connect() as db:
            async with db.execute(
                f"SELECT {_SESSION_COLS} FROM sesiones "
                "WHERE substr(session_id, 1, ?) = ? ORDER BY session_id",
                (len(prefix), prefix),
            ) as cur:
                rows = await cur.fetchall()
        return [_session(f) for f in rows]

    async def rename(
        self, user_id: str, session_id: str, title: str, now_ts: datetime
    ) -> Session | None:
        await self.ensure_schema()
        async with self._connect() as db:
            cur = await db.execute(
                "UPDATE sesiones SET titulo = ?, actualizada = ? "
                "WHERE usuario_id = ? AND session_id = ?",
                (title, _iso(now_ts), user_id, session_id),
            )
            await db.commit()
            if cur.rowcount != 1:
                return None
        return await self.get(user_id, session_id)

    async def headline_if_empty(self, user_id: str, session_id: str, title: str) -> Session | None:
        """Pone el título automático SOLO si la sesión persistente aún no tiene ninguno.

        Es el único camino del título automático y es atómico: un renombrado que llegó
        mientras el LLM pensaba gana siempre (la condición vive en el ``UPDATE``). No toca
        ``actualizada``. ``None`` si no se escribió (borrada, renombrada, Bandeja).
        """
        await self.ensure_schema()
        async with self._connect() as db:
            cur = await db.execute(
                "UPDATE sesiones SET titulo = ? "
                "WHERE usuario_id = ? AND session_id = ? AND tipo = ? AND titulo IS NULL",
                (title, user_id, session_id, PERSISTENT_TYPE),
            )
            await db.commit()
            if cur.rowcount != 1:
                return None
        return await self.get(user_id, session_id)

    async def delete(self, user_id: str, session_id: str) -> bool:
        """Borra la sesión, sus eventos durables, su cursor de leído, su sitio en una carpeta,
        sus dispositivos y las instrucciones heredadas, en UNA transacción.

        Los eventos llevan el contenido de la sesión (``message.created``): S2 pide que el
        contexto desaparezca de la base de datos. Algunos cargan el id en ``$.session_id`` y
        otros (``session.created``/``session.updated``) en ``$.session.session_id``.
        ``True`` si la fila existía.
        """
        await self.ensure_schema()
        async with self._connect() as db:
            await db.execute(
                "DELETE FROM eventos WHERE usuario_id = ? AND COALESCE("
                "json_extract(payload, '$.session_id'), "
                "json_extract(payload, '$.session.session_id')) = ?",
                (user_id, session_id),
            )
            await db.execute(
                "DELETE FROM leidos WHERE usuario_id = ? AND session_id = ?",
                (user_id, session_id),
            )
            await db.execute(
                "DELETE FROM marcas_no_leido WHERE usuario_id = ? AND session_id = ?",
                (user_id, session_id),
            )
            await db.execute(
                "DELETE FROM instrucciones_sesion WHERE usuario_id = ? AND session_id = ?",
                (user_id, session_id),
            )
            await db.execute(
                "DELETE FROM carpeta_sesiones WHERE usuario_id = ? AND session_id = ?",
                (user_id, session_id),
            )
            cur = await db.execute(
                "DELETE FROM sesiones WHERE usuario_id = ? AND session_id = ?",
                (user_id, session_id),
            )
            if cur.rowcount == 1:  # sin dueño propio: solo si la sesión era de este usuario
                await db.execute(
                    "DELETE FROM dispositivos_sesion WHERE session_id = ?", (session_id,)
                )
            await db.commit()
            return cur.rowcount == 1

    async def truncate_events(self, user_id: str, session_id: str, from_id: int) -> int:
        """Rebobinar: borra los ``message.created`` de la sesión posteriores al último cuyo
        ``$.message.id`` es menor que ``from_id`` (0 si no hay ninguno).

        Así también cae el eco sin id del mensaje de usuario de un turno de texto. Devuelve
        cuántos borró.
        """
        await self.ensure_schema()
        same_session = (
            "usuario_id = ? AND tipo = 'message.created' "
            "AND json_extract(payload, '$.session_id') = ?"
        )
        async with self._connect() as db:
            cur = await db.execute(
                f"DELETE FROM eventos WHERE {same_session} AND seq > COALESCE("
                f"(SELECT MAX(seq) FROM eventos WHERE {same_session} "
                "AND json_extract(payload, '$.message.id') < ?), 0)",
                (user_id, session_id, user_id, session_id, from_id),
            )
            await db.commit()
            return cur.rowcount

    async def delete_message_events(
        self, user_id: str, session_id: str, message_ids: Sequence[int]
    ) -> None:
        """Borra los ``message.created`` guardados de estos mensajes (retirados de la cola)."""
        if not message_ids:
            return
        await self.ensure_schema()
        marks = ", ".join("?" for _ in message_ids)
        async with self._connect() as db:
            await db.execute(
                "DELETE FROM eventos WHERE usuario_id = ? AND tipo = 'message.created' "
                "AND json_extract(payload, '$.session_id') = ? "
                f"AND json_extract(payload, '$.message.id') IN ({marks})",
                (user_id, session_id, *message_ids),
            )
            await db.commit()

    # --- instrucciones (solo lo heredado: ver ``instructions.py``) -------------------

    async def legacy_instructions(self, session_id: str | None = None) -> list[LegacyInstructions]:
        """Lo que una versión anterior guardó acá y aún no pasó al ``history.db`` del agente."""
        await self.ensure_schema()
        only = "" if session_id is None else " WHERE i.session_id = ?"
        params = () if session_id is None else (session_id,)
        async with self._connect() as db:
            rows = await db.execute_fetchall(
                "SELECT i.session_id, s.agent_id, i.texto FROM instrucciones_sesion i "
                f"JOIN sesiones s ON s.session_id = i.session_id{only}",
                params,
            )
        return [LegacyInstructions(*row) for row in rows]

    async def drop_legacy_instructions(self, session_id: str) -> None:
        await self.ensure_schema()
        async with self._connect() as db:
            await db.execute("DELETE FROM instrucciones_sesion WHERE session_id = ?", (session_id,))
            await db.commit()

    # --- eventos durables ---------------------------------------------------------

    async def add_event(
        self, user_id: str, kind: str, payload: dict[str, Any], now_ts: datetime
    ) -> int:
        await self.ensure_schema()
        async with self._connect() as db:
            cur = await db.execute(
                "INSERT INTO eventos (usuario_id, tipo, payload, creado) VALUES (?, ?, ?, ?)",
                (user_id, kind, json.dumps(payload, ensure_ascii=False), _iso(now_ts)),
            )
            await db.commit()
            seq = cur.lastrowid
        assert seq is not None
        return seq

    async def events_since(self, user_id: str, seq: int) -> list[Event]:
        """Durables del usuario con ``seq`` MAYOR que el dado, en orden."""
        await self.ensure_schema()
        async with self._connect() as db:
            async with db.execute(
                "SELECT seq, usuario_id, tipo, payload, creado FROM eventos "
                "WHERE usuario_id = ? AND seq > ? ORDER BY seq ASC",
                (user_id, seq),
            ) as cur:
                rows = await cur.fetchall()
        return [
            Event(f[0], f[1], f[2], json.loads(f[3]), datetime.fromisoformat(f[4])) for f in rows
        ]

    async def purge_events(self, before: datetime) -> int:
        """Borra los eventos anteriores a ``before`` y recuerda hasta qué ``seq``."""
        await self.ensure_schema()
        async with self._connect() as db:
            async with db.execute(
                "SELECT MAX(seq) FROM eventos WHERE creado < ?", (_iso(before),)
            ) as cur:
                row = await cur.fetchone()
            limit = row[0] if row else None
            if limit is None:
                return 0
            cur2 = await db.execute("DELETE FROM eventos WHERE seq <= ?", (limit,))
            await db.execute(
                "INSERT INTO meta (clave, valor) VALUES ('purgado_hasta', ?) "
                "ON CONFLICT(clave) DO UPDATE SET valor = MAX(valor, excluded.valor)",
                (limit,),
            )
            await db.commit()
            return cur2.rowcount

    async def purged_until(self) -> int:
        """Mayor ``seq`` que alguna purga ya borró (0 si nunca se purgó)."""
        await self.ensure_schema()
        async with self._connect() as db:
            async with db.execute("SELECT valor FROM meta WHERE clave = 'purgado_hasta'") as cur:
                row = await cur.fetchone()
        return int(row[0]) if row else 0

    async def highest_seq(self) -> int:
        """Mayor ``seq`` asignado alguna vez en esta base, aunque su evento ya se haya borrado
        (0 si nunca hubo ninguno)."""
        await self.ensure_schema()
        async with self._connect() as db:
            async with db.execute("SELECT seq FROM sqlite_sequence WHERE name = 'eventos'") as cur:
                row = await cur.fetchone()
        return int(row[0]) if row else 0

    # --- leídos -------------------------------------------------------------------

    async def mark_read(self, user_id: str, session_id: str, seq: int) -> None:
        """Mueve el cursor SOLO hacia adelante (un ``seq`` menor no lo retrocede) y quita
        la marca manual de no leída."""
        await self.ensure_schema()
        async with self._connect() as db:
            await db.execute(
                "DELETE FROM marcas_no_leido WHERE usuario_id = ? AND session_id = ?",
                (user_id, session_id),
            )
            await db.execute(
                "INSERT INTO leidos (usuario_id, session_id, ultimo_seq) VALUES (?, ?, ?) "
                "ON CONFLICT(usuario_id, session_id) "
                "DO UPDATE SET ultimo_seq = MAX(ultimo_seq, excluded.ultimo_seq)",
                (user_id, session_id, seq),
            )
            await db.commit()

    async def mark_unread(self, user_id: str, session_id: str) -> None:
        """Marca la sesión como no leída a mano: cuenta al menos 1 hasta que se lea."""
        await self.ensure_schema()
        async with self._connect() as db:
            await db.execute(
                "INSERT OR IGNORE INTO marcas_no_leido (usuario_id, session_id) VALUES (?, ?)",
                (user_id, session_id),
            )
            await db.commit()

    async def last_seq(self, user_id: str) -> int:
        """Mayor ``seq`` durable del usuario (0 si no tiene)."""
        await self.ensure_schema()
        async with self._connect() as db:
            async with db.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM eventos WHERE usuario_id = ?", (user_id,)
            ) as cur:
                row = await cur.fetchone()
        return int(row[0]) if row else 0

    async def unread_items(self, user_id: str) -> dict[str, int]:
        """``message.created`` posteriores al cursor, por sesión (solo las que tienen);
        una sesión marcada a mano como no leída cuenta al menos 1."""
        await self.ensure_schema()
        async with self._connect() as db:
            async with db.execute(
                "SELECT json_extract(e.payload, '$.session_id') AS sid, COUNT(*) "
                "FROM eventos e "
                "WHERE e.usuario_id = ? AND e.tipo = 'message.created' "
                "AND e.seq > COALESCE((SELECT l.ultimo_seq FROM leidos l "
                "WHERE l.usuario_id = e.usuario_id "
                "AND l.session_id = json_extract(e.payload, '$.session_id')), 0) "
                "GROUP BY sid",
                (user_id,),
            ) as cur:
                rows = await cur.fetchall()
            async with db.execute(
                "SELECT session_id FROM marcas_no_leido WHERE usuario_id = ?", (user_id,)
            ) as cur:
                marked = [f[0] for f in await cur.fetchall()]
        count = {f[0]: int(f[1]) for f in rows if f[0] is not None}
        for sid in marked:
            count[sid] = max(count.get(sid, 0), 1)
        return count
