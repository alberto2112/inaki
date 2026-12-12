"""``gateway.db``: sesiones, eventos durables y cursores de leído.

Mismo estilo que ``dispositivos``: esquema perezoso, una conexión por operación y
tiempos en UTC. Solo hay sesiones PERSISTENTES y la Bandeja; las efímeras no existen
en el servidor. ``eventos`` guarda únicamente lo durable (lo transitorio nunca toca el
disco) y ``meta.purgado_hasta`` recuerda hasta qué ``seq`` llegó la última purga, para
saber si un ``Last-Event-ID`` quedó fuera de lo que la retención conserva.
"""

from __future__ import annotations

import json
import logging
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiosqlite

logger = logging.getLogger(__name__)

TIPO_PERSISTENTE = "persistente"
TIPO_BANDEJA = "bandeja"

_ESQUEMA = (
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
    # Instrucciones propias de una sesión: una fila solo si tiene; vaciarlas borra la fila.
    """
    CREATE TABLE IF NOT EXISTS instrucciones_sesion (
        session_id TEXT PRIMARY KEY,
        usuario_id TEXT NOT NULL,
        texto      TEXT NOT NULL
    )
    """,
    "CREATE TABLE IF NOT EXISTS meta (clave TEXT PRIMARY KEY, valor INTEGER NOT NULL)",
)


@dataclass(frozen=True)
class Sesion:
    session_id: str
    usuario_id: str
    agent_id: str
    tipo: str
    titulo: str | None
    creada: datetime
    actualizada: datetime


@dataclass(frozen=True)
class Evento:
    seq: int
    usuario_id: str
    tipo: str
    payload: dict[str, Any]
    creado: datetime


def generar_session_id() -> str:
    """Id ordenable por tiempo e impredecible: ms desde epoch en hex + 64 bits al azar."""
    return f"{int(time.time() * 1000):012x}{secrets.token_hex(8)}"


def _iso(momento: datetime) -> str:
    return momento.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _sesion(fila: Any) -> Sesion:
    return Sesion(
        session_id=fila[0],
        usuario_id=fila[1],
        agent_id=fila[2],
        tipo=fila[3],
        titulo=fila[4],
        creada=datetime.fromisoformat(fila[5]),
        actualizada=datetime.fromisoformat(fila[6]),
    )


_COLS_SESION = "session_id, usuario_id, agent_id, tipo, titulo, creada, actualizada"


class SqliteSesiones:
    def __init__(self, db_path: str | Path) -> None:
        self._db_path = str(Path(db_path).expanduser())
        self._schema_ready = False

    def _connect(self) -> aiosqlite.Connection:
        Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        return aiosqlite.connect(self._db_path)

    async def ensure_schema(self) -> None:
        if self._schema_ready:
            return
        async with self._connect() as db:
            for sentencia in _ESQUEMA:
                await db.execute(sentencia)
            await db.commit()
        self._schema_ready = True

    # --- sesiones -----------------------------------------------------------------

    async def crear(
        self,
        usuario_id: str,
        agent_id: str,
        tipo: str,
        titulo: str | None,
        ahora: datetime,
        session_id: str | None = None,
    ) -> Sesion:
        await self.ensure_schema()
        sid = session_id or generar_session_id()
        async with self._connect() as db:
            await db.execute(
                f"INSERT INTO sesiones ({_COLS_SESION}) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (sid, usuario_id, agent_id, tipo, titulo, _iso(ahora), _iso(ahora)),
            )
            await db.commit()
        return Sesion(sid, usuario_id, agent_id, tipo, titulo, ahora, ahora)

    async def asegurar_bandeja(
        self, usuario_id: str, agent_id: str, ahora: datetime
    ) -> tuple[Sesion, bool]:
        """La Bandeja de ``(usuario, agente)`` y si esta llamada la CREÓ."""
        await self.ensure_schema()
        sid = generar_session_id()
        async with self._connect() as db:
            cur = await db.execute(
                f"INSERT OR IGNORE INTO sesiones ({_COLS_SESION}) "
                "VALUES (?, ?, ?, 'bandeja', 'Bandeja', ?, ?)",
                (sid, usuario_id, agent_id, _iso(ahora), _iso(ahora)),
            )
            creada = cur.rowcount == 1
            await db.commit()
            async with db.execute(
                f"SELECT {_COLS_SESION} FROM sesiones "
                "WHERE usuario_id = ? AND agent_id = ? AND tipo = 'bandeja'",
                (usuario_id, agent_id),
            ) as cur2:
                fila = await cur2.fetchone()
        assert fila is not None  # recién insertada o preexistente
        return _sesion(fila), creada

    async def obtener(self, usuario_id: str, session_id: str) -> Sesion | None:
        """La sesión SOLO si es de ese usuario: la ajena es indistinguible de la inexistente."""
        await self.ensure_schema()
        async with self._connect() as db:
            async with db.execute(
                f"SELECT {_COLS_SESION} FROM sesiones WHERE usuario_id = ? AND session_id = ?",
                (usuario_id, session_id),
            ) as cur:
                fila = await cur.fetchone()
        return _sesion(fila) if fila else None

    async def obtener_por_id(self, session_id: str) -> Sesion | None:
        """La sesión por su id SIN mirar de quién es (``session_id`` es único en la tabla).

        Solo para el camino proactivo, que llega con la ``session_id`` pelada (``bg-N``):
        el llamador decide después si el dueño y el agente corresponden.
        """
        await self.ensure_schema()
        async with self._connect() as db:
            async with db.execute(
                f"SELECT {_COLS_SESION} FROM sesiones WHERE session_id = ?", (session_id,)
            ) as cur:
                fila = await cur.fetchone()
        return _sesion(fila) if fila else None

    async def tocar(self, usuario_id: str, session_id: str, ahora: datetime) -> None:
        """Marca ``actualizada`` = ``ahora`` (nunca retrocede): ordena la lista de sesiones."""
        await self.ensure_schema()
        async with self._connect() as db:
            await db.execute(
                "UPDATE sesiones SET actualizada = ? "
                "WHERE usuario_id = ? AND session_id = ? AND actualizada < ?",
                (_iso(ahora), usuario_id, session_id, _iso(ahora)),
            )
            await db.commit()

    async def listar(self, usuario_id: str) -> list[Sesion]:
        await self.ensure_schema()
        async with self._connect() as db:
            async with db.execute(
                f"SELECT {_COLS_SESION} FROM sesiones WHERE usuario_id = ? "
                "ORDER BY actualizada DESC, session_id DESC",
                (usuario_id,),
            ) as cur:
                filas = await cur.fetchall()
        return [_sesion(f) for f in filas]

    async def renombrar(
        self, usuario_id: str, session_id: str, titulo: str, ahora: datetime
    ) -> Sesion | None:
        await self.ensure_schema()
        async with self._connect() as db:
            cur = await db.execute(
                "UPDATE sesiones SET titulo = ?, actualizada = ? "
                "WHERE usuario_id = ? AND session_id = ?",
                (titulo, _iso(ahora), usuario_id, session_id),
            )
            await db.commit()
            if cur.rowcount != 1:
                return None
        return await self.obtener(usuario_id, session_id)

    async def titular_si_vacio(
        self, usuario_id: str, session_id: str, titulo: str
    ) -> Sesion | None:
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
                (titulo, usuario_id, session_id, TIPO_PERSISTENTE),
            )
            await db.commit()
            if cur.rowcount != 1:
                return None
        return await self.obtener(usuario_id, session_id)

    async def borrar(self, usuario_id: str, session_id: str) -> bool:
        """Borra la sesión, sus eventos durables, su cursor de leído y sus instrucciones,
        en UNA transacción.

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
                (usuario_id, session_id),
            )
            await db.execute(
                "DELETE FROM leidos WHERE usuario_id = ? AND session_id = ?",
                (usuario_id, session_id),
            )
            await db.execute(
                "DELETE FROM marcas_no_leido WHERE usuario_id = ? AND session_id = ?",
                (usuario_id, session_id),
            )
            await db.execute(
                "DELETE FROM instrucciones_sesion WHERE usuario_id = ? AND session_id = ?",
                (usuario_id, session_id),
            )
            cur = await db.execute(
                "DELETE FROM sesiones WHERE usuario_id = ? AND session_id = ?",
                (usuario_id, session_id),
            )
            await db.commit()
            return cur.rowcount == 1

    # --- instrucciones -------------------------------------------------------------

    async def fijar_instrucciones(self, usuario_id: str, session_id: str, texto: str) -> None:
        """Guarda las instrucciones de la sesión; un texto vacío las borra.

        Solo escribe si la sesión existe y es del usuario (la condición vive en el
        ``INSERT``): una sesión borrada entre medias no deja una fila huérfana.
        """
        await self.ensure_schema()
        async with self._connect() as db:
            if texto:
                await db.execute(
                    "INSERT INTO instrucciones_sesion (session_id, usuario_id, texto) "
                    "SELECT ?, ?, ? WHERE EXISTS (SELECT 1 FROM sesiones "
                    "WHERE usuario_id = ? AND session_id = ?) "
                    "ON CONFLICT(session_id) DO UPDATE SET texto = excluded.texto",
                    (session_id, usuario_id, texto, usuario_id, session_id),
                )
            else:
                await db.execute(
                    "DELETE FROM instrucciones_sesion WHERE usuario_id = ? AND session_id = ?",
                    (usuario_id, session_id),
                )
            await db.commit()

    async def instrucciones(self, session_id: str) -> str:
        """Las instrucciones de la sesión por su id (único en la tabla); ``""`` si no tiene."""
        await self.ensure_schema()
        async with self._connect() as db:
            async with db.execute(
                "SELECT texto FROM instrucciones_sesion WHERE session_id = ?", (session_id,)
            ) as cur:
                fila = await cur.fetchone()
        return str(fila[0]) if fila else ""

    # --- eventos durables ---------------------------------------------------------

    async def agregar_evento(
        self, usuario_id: str, tipo: str, payload: dict[str, Any], ahora: datetime
    ) -> int:
        await self.ensure_schema()
        async with self._connect() as db:
            cur = await db.execute(
                "INSERT INTO eventos (usuario_id, tipo, payload, creado) VALUES (?, ?, ?, ?)",
                (usuario_id, tipo, json.dumps(payload, ensure_ascii=False), _iso(ahora)),
            )
            await db.commit()
            seq = cur.lastrowid
        assert seq is not None
        return seq

    async def eventos_desde(self, usuario_id: str, seq: int) -> list[Evento]:
        """Durables del usuario con ``seq`` MAYOR que el dado, en orden."""
        await self.ensure_schema()
        async with self._connect() as db:
            async with db.execute(
                "SELECT seq, usuario_id, tipo, payload, creado FROM eventos "
                "WHERE usuario_id = ? AND seq > ? ORDER BY seq ASC",
                (usuario_id, seq),
            ) as cur:
                filas = await cur.fetchall()
        return [
            Evento(f[0], f[1], f[2], json.loads(f[3]), datetime.fromisoformat(f[4])) for f in filas
        ]

    async def purgar_eventos(self, antes_de: datetime) -> int:
        """Borra los eventos anteriores a ``antes_de`` y recuerda hasta qué ``seq``."""
        await self.ensure_schema()
        async with self._connect() as db:
            async with db.execute(
                "SELECT MAX(seq) FROM eventos WHERE creado < ?", (_iso(antes_de),)
            ) as cur:
                fila = await cur.fetchone()
            tope = fila[0] if fila else None
            if tope is None:
                return 0
            cur2 = await db.execute("DELETE FROM eventos WHERE seq <= ?", (tope,))
            await db.execute(
                "INSERT INTO meta (clave, valor) VALUES ('purgado_hasta', ?) "
                "ON CONFLICT(clave) DO UPDATE SET valor = MAX(valor, excluded.valor)",
                (tope,),
            )
            await db.commit()
            return cur2.rowcount

    async def purgado_hasta(self) -> int:
        """Mayor ``seq`` que alguna purga ya borró (0 si nunca se purgó)."""
        await self.ensure_schema()
        async with self._connect() as db:
            async with db.execute("SELECT valor FROM meta WHERE clave = 'purgado_hasta'") as cur:
                fila = await cur.fetchone()
        return int(fila[0]) if fila else 0

    # --- leídos -------------------------------------------------------------------

    async def marcar_leido(self, usuario_id: str, session_id: str, seq: int) -> None:
        """Mueve el cursor SOLO hacia adelante (un ``seq`` menor no lo retrocede) y quita
        la marca manual de no leída."""
        await self.ensure_schema()
        async with self._connect() as db:
            await db.execute(
                "DELETE FROM marcas_no_leido WHERE usuario_id = ? AND session_id = ?",
                (usuario_id, session_id),
            )
            await db.execute(
                "INSERT INTO leidos (usuario_id, session_id, ultimo_seq) VALUES (?, ?, ?) "
                "ON CONFLICT(usuario_id, session_id) "
                "DO UPDATE SET ultimo_seq = MAX(ultimo_seq, excluded.ultimo_seq)",
                (usuario_id, session_id, seq),
            )
            await db.commit()

    async def marcar_no_leida(self, usuario_id: str, session_id: str) -> None:
        """Marca la sesión como no leída a mano: cuenta al menos 1 hasta que se lea."""
        await self.ensure_schema()
        async with self._connect() as db:
            await db.execute(
                "INSERT OR IGNORE INTO marcas_no_leido (usuario_id, session_id) VALUES (?, ?)",
                (usuario_id, session_id),
            )
            await db.commit()

    async def ultimo_seq(self, usuario_id: str) -> int:
        """Mayor ``seq`` durable del usuario (0 si no tiene)."""
        await self.ensure_schema()
        async with self._connect() as db:
            async with db.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM eventos WHERE usuario_id = ?", (usuario_id,)
            ) as cur:
                fila = await cur.fetchone()
        return int(fila[0]) if fila else 0

    async def no_leidos(self, usuario_id: str) -> dict[str, int]:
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
                (usuario_id,),
            ) as cur:
                filas = await cur.fetchall()
            async with db.execute(
                "SELECT session_id FROM marcas_no_leido WHERE usuario_id = ?", (usuario_id,)
            ) as cur:
                marcadas = [f[0] for f in await cur.fetchall()]
        cuenta = {f[0]: int(f[1]) for f in filas if f[0] is not None}
        for sid in marcadas:
            cuenta[sid] = max(cuenta.get(sid, 0), 1)
        return cuenta
