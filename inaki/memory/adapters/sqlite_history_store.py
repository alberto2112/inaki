"""
SQLiteHistoryStore — historial de conversación persistido en SQLite.

Un registro por mensaje: tabla `history` en data/history.db.
Se persisten mensajes user y assistant siempre; los mensajes tool (par
assistant+tool_calls ↔ tool_results) solo cuando el agente activa
`chat_history.persist_tool_calls` (ver nota de migración `persist-tool-calls`).

Schema:
  history     — una fila por mensaje con flag `infused` (0=pendiente, 1=procesado).
                Incluye columnas `channel` y `chat_id` para múltiples canales/grupos,
                y `tool_calls`/`tool_call_id` (NULL salvo en el rastro de tool calls).
                `full_ref`/`full_content` guardan el output COMPLETO de un tool result
                que se persistió truncado (NULL en el resto): viven y mueren con la
                fila, así que `trim`/`clear` los purgan sin tarea aparte.
                `origin` marca los `user` que no escribió la persona (prompt del
                scheduler, resultado `[bg-N]`); NULL = lo escribió el usuario.
                `client_message_id` es el id que le puso el cliente (único en su scope).
                `tool_ok` dice si la tool terminó bien (0/1, solo en filas `tool`);
                NULL = no se sabe.
                `delivery` dice dónde está un `user` que el agente no leyó: `encolado`
                (espera al turno vivo) o `depositado` (sin turno); NULL = ya lo leyó.
  agent_state — una fila por agente con el estado conversacional (sticky TTLs)
                serializado en JSON.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncIterator

import aiosqlite

from inaki.kernel.domain.conversation_state import ConversationState
from inaki.kernel.domain.protocol_history import normalize_protocol_groups
from inaki.kernel.ports.history_port import (
    IHistoryStore,
    PendingBatch,
    ToolOutputArchive,
)
from inaki.shared.conversation_instructions import clean_instructions
from inaki.shared.identity import IdentityScope
from inaki.shared.message import Message, MessageDelivery, MessageOrigin, Role

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class HistoryStoreSettings:
    """Settings VO del store — el container lo mapea desde ``ChatHistoryConfig``.

    El adapter declara lo que necesita (path ya resuelto + límite de mensajes)
    sin conocer el schema YAML de ``inaki/config``. ``merge_chats`` no viaja acá:
    es semántica del use case (``MemorySettings``), no del storage.
    """

    db_filename: str
    max_messages: int = 0  # 0 = sin límite; N = últimos N mensajes conversacionales al LLM


_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS history (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id     TEXT    NOT NULL,
    role         TEXT    NOT NULL,
    content      TEXT    NOT NULL,
    created_at   TEXT    NOT NULL,
    infused      INTEGER NOT NULL DEFAULT 0,
    channel      TEXT    NOT NULL DEFAULT '',
    chat_id      TEXT    NOT NULL DEFAULT '',
    tool_calls   TEXT,
    tool_call_id TEXT,
    full_ref     TEXT,
    full_content TEXT,
    origin       TEXT,
    client_message_id TEXT,
    tool_ok      INTEGER,
    delivery     TEXT
);
"""

# Columnas que una base creada por una versión anterior puede no tener.
_ADDED_COLUMNS = (("client_message_id", "TEXT"), ("tool_ok", "INTEGER"), ("delivery", "TEXT"))

# Roles que SÍ se persisten. TOOL entra con persist-tool-calls; el resto
# (SYSTEM, TOOL_RESULT) nunca toca la DB.
_PERSISTED_ROLES = (Role.USER, Role.ASSISTANT, Role.TOOL)

# Lista de columnas de los SELECT de mensajes (incluye las de persist-tool-calls).
# `full_content` queda AFUERA a propósito: el contexto del LLM solo ve el content
# truncado; el completo sale únicamente por `get_tool_output`.
_COLS = (
    "role, content, created_at, channel, chat_id, tool_calls, tool_call_id, origin, "
    "client_message_id, tool_ok, delivery"
)

# Lo encolado no existe para el agente hasta que el drenaje lo lee: ni contexto ni memoria.
_NOT_QUEUED = f"delivery IS NOT '{MessageDelivery.QUEUED.value}'"

# Índice principal: consultas filtradas por agente + canal + chat + posición.
_CREATE_INDEX = """
CREATE INDEX IF NOT EXISTS idx_history_agent_channel
ON history(agent_id, channel, chat_id, id);
"""

_CREATE_INFUSED_INDEX = """
CREATE INDEX IF NOT EXISTS idx_history_uninfused ON history(agent_id, infused);
"""

# Índice secundario para consultas cross-agent por canal/chat (p. ej. auditoría).
_CREATE_CHANNEL_CHAT_INDEX = """
CREATE INDEX IF NOT EXISTS idx_history_channel_chat ON history(channel, chat_id);
"""

# Lookup de `get_tool_output`. Parcial: casi ninguna fila tiene output archivado.
_CREATE_FULL_REF_INDEX = """
CREATE INDEX IF NOT EXISTS idx_history_full_ref ON history(agent_id, full_ref)
WHERE full_ref IS NOT NULL;
"""

# Un id de cliente nombra UN mensaje de su conversación: la base misma rechaza el repetido.
_CREATE_CLIENT_MESSAGE_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS idx_history_client_message
ON history(agent_id, channel, chat_id, client_message_id)
WHERE client_message_id IS NOT NULL;
"""

_CREATE_STATE_TABLE = """
CREATE TABLE IF NOT EXISTS agent_state (
    agent_id   TEXT    NOT NULL,
    channel    TEXT    NOT NULL DEFAULT '',
    chat_id    TEXT    NOT NULL DEFAULT '',
    state_json TEXT    NOT NULL,
    updated_at TEXT    NOT NULL,
    PRIMARY KEY (agent_id, channel, chat_id)
);
"""

# Identidad por CONVERSACIÓN (no por fila de history). ``clear`` no la toca.
_CREATE_IDENTITY_TABLE = """
CREATE TABLE IF NOT EXISTS conversation_identity (
    agent_id         TEXT NOT NULL,
    channel          TEXT NOT NULL,
    chat_id          TEXT NOT NULL,
    identity_channel TEXT NOT NULL,
    identity_chat_id TEXT NOT NULL,
    PRIMARY KEY (agent_id, channel, chat_id)
);
"""

# Instrucciones propias de una conversación: una fila solo si tiene. ``clear`` no la toca.
_CREATE_INSTRUCTIONS_TABLE = """
CREATE TABLE IF NOT EXISTS conversation_instructions (
    agent_id TEXT NOT NULL,
    channel  TEXT NOT NULL,
    chat_id  TEXT NOT NULL,
    text     TEXT NOT NULL,
    PRIMARY KEY (agent_id, channel, chat_id)
);
"""


def _escape_like(text: str) -> str:
    """Escapa los comodines de ``LIKE`` (``%`` ``_``) y el propio ``\\`` para
    tratar la query como literal. Se usa junto a ``ESCAPE '\\'`` en el SQL."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _build_where_filters(
    agent_id: str,
    channel: str | None = None,
    chat_id: str | None = None,
) -> tuple[str, tuple]:
    """
    Construye la cláusula WHERE para consultas de historial.

    Siempre filtra por ``agent_id``. Agrega filtros opcionales por ``channel``
    y ``chat_id`` cuando se proveen valores no-None.

    Retorna la cadena de condiciones y la tupla de parámetros para sqlite.
    """
    conditions = ["agent_id = ?"]
    params: list = [agent_id]

    if channel is not None:
        conditions.append("channel = ?")
        params.append(channel)

    if chat_id is not None:
        conditions.append("chat_id = ?")
        params.append(chat_id)

    return " AND ".join(conditions), tuple(params)


class SQLiteHistoryStore(IHistoryStore):
    def __init__(self, cfg: HistoryStoreSettings) -> None:
        self._db_path = cfg.db_filename
        self._max_n = cfg.max_messages
        Path(cfg.db_filename).parent.mkdir(parents=True, exist_ok=True)

    @asynccontextmanager
    async def _conn(self) -> AsyncIterator[aiosqlite.Connection]:
        async with aiosqlite.connect(self._db_path) as conn:
            conn.row_factory = aiosqlite.Row
            yield conn

    async def _ensure_schema(self, conn: aiosqlite.Connection) -> None:
        await conn.execute(_CREATE_TABLE)
        await self._add_missing_columns(conn)
        await conn.execute(_CREATE_INDEX)
        await conn.execute(_CREATE_INFUSED_INDEX)
        await conn.execute(_CREATE_CHANNEL_CHAT_INDEX)
        await conn.execute(_CREATE_FULL_REF_INDEX)
        await conn.execute(_CREATE_STATE_TABLE)
        await conn.execute(_CREATE_IDENTITY_TABLE)
        await conn.execute(_CREATE_INSTRUCTIONS_TABLE)
        await conn.execute(_CREATE_CLIENT_MESSAGE_INDEX)
        await conn.commit()

    @staticmethod
    async def _add_missing_columns(conn: aiosqlite.Connection) -> None:
        """Agrega a una base ya creada las columnas de :data:`_ADDED_COLUMNS` (idempotente)."""
        columns = {r["name"] for r in await conn.execute_fetchall("PRAGMA table_info(history)")}
        for column, kind in _ADDED_COLUMNS:
            if column in columns:
                continue
            try:
                await conn.execute(f"ALTER TABLE history ADD COLUMN {column} {kind}")
            except sqlite3.OperationalError as exc:
                # Otra conexión la agregó entre el chequeo y el ALTER: ya está. El resto sube.
                if "duplicate column name" not in str(exc).lower():
                    raise

    async def append(
        self,
        agent_id: str,
        message: Message,
        channel: str = "",
        chat_id: str = "",
        *,
        full_output: ToolOutputArchive | None = None,
    ) -> int | None:
        if message.role not in _PERSISTED_ROLES:
            return None

        if message.timestamp is None:
            message.timestamp = datetime.now(timezone.utc)

        ts = message.timestamp.isoformat()
        # tool_calls viaja como JSON; NULL cuando el mensaje no lleva (texto normal).
        tool_calls_json = (
            json.dumps(message.tool_calls, ensure_ascii=False) if message.tool_calls else None
        )

        async with self._conn() as conn:
            await self._ensure_schema(conn)
            cursor = await conn.execute(
                "INSERT INTO history "
                "(agent_id, role, content, created_at, channel, chat_id, tool_calls, "
                "tool_call_id, full_ref, full_content, origin, client_message_id, "
                "tool_ok, delivery) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    agent_id,
                    message.role.value,
                    message.content,
                    ts,
                    channel,
                    chat_id,
                    tool_calls_json,
                    message.tool_call_id,
                    full_output.ref if full_output else None,
                    full_output.content if full_output else None,
                    message.origin.value if message.origin else None,
                    message.client_message_id,
                    message.tool_ok,
                    message.delivery.value if message.delivery else None,
                ),
            )
            await conn.commit()
            return cursor.lastrowid

    async def get_tool_output(self, agent_id: str, ref: str) -> str | None:
        async with self._conn() as conn:
            await self._ensure_schema(conn)
            rows = list(
                await conn.execute_fetchall(
                    "SELECT full_content FROM history WHERE agent_id = ? AND full_ref = ? "
                    "ORDER BY id DESC LIMIT 1",
                    (agent_id, ref),
                )
            )
        return rows[0]["full_content"] if rows else None

    async def update_content(
        self,
        agent_id: str,
        message_id: int,
        new_content: str,
    ) -> bool:
        async with self._conn() as conn:
            await self._ensure_schema(conn)
            cursor = await conn.execute(
                "UPDATE history SET content = ? WHERE agent_id = ? AND id = ?",
                (new_content, agent_id, message_id),
            )
            await conn.commit()
            return (cursor.rowcount or 0) > 0

    async def load(
        self,
        agent_id: str,
        channel: str | None = None,
        chat_id: str | None = None,
        before_id: int | None = None,
    ) -> list[Message]:
        filters, params = _build_where_filters(agent_id, channel=channel, chat_id=chat_id)
        filters += f" AND {_NOT_QUEUED}"
        if before_id is not None:
            filters += " AND id < ?"
            params = (*params, before_id)
        async with self._conn() as conn:
            await self._ensure_schema(conn)
            if self._max_n > 0:
                # La ventana cuenta mensajes CONVERSACIONALES (user + assistant de
                # texto), NO filas — mismo criterio que `trim`. Contando filas, el
                # rastro protocolar (`tool` results y el `assistant` con
                # `tool_calls`) se comía la ventana: el agente que más usaba tools
                # era el que menos conversación veía (ver nota de migración
                # `ventana-cuenta-conversacion`).
                #
                # El corte es el id del `max_n`-ésimo conversacional más reciente
                # del scope; se trae todo desde ahí, rastro incluido. Con menos
                # conversación que la ventana, la subconsulta da NULL → sin corte.
                # Si el corte cae dentro de un grupo protocolar (un mensaje
                # intercalado), `normalize_protocol_groups` lo normaliza abajo.
                rows = list(
                    await conn.execute_fetchall(
                        f"SELECT {_COLS} FROM history WHERE {filters} AND id >= COALESCE(("
                        f"  SELECT id FROM history WHERE {filters}"
                        "   AND role IN ('user', 'assistant') AND tool_calls IS NULL"
                        "   ORDER BY id DESC LIMIT 1 OFFSET ?"
                        "), 0) ORDER BY id ASC",
                        (*params, *params, self._max_n - 1),
                    )
                )
            else:
                rows = list(
                    await conn.execute_fetchall(
                        f"SELECT {_COLS} FROM history WHERE {filters} ORDER BY id ASC",
                        params,
                    )
                )
            msgs = [self._row_to_message(r) for r in rows]
        return normalize_protocol_groups(msgs)

    async def load_page(
        self,
        agent_id: str,
        channel: str,
        chat_id: str,
        before_id: int | None,
        limit: int,
    ) -> list[tuple[int, Message]]:
        filters, params = _build_where_filters(agent_id, channel=channel, chat_id=chat_id)
        if before_id is not None:
            filters += " AND id < ?"
            params = (*params, before_id)
        async with self._conn() as conn:
            await self._ensure_schema(conn)
            rows = list(
                await conn.execute_fetchall(
                    f"SELECT id, {_COLS} FROM history WHERE {filters} ORDER BY id DESC LIMIT ?",
                    (*params, max(limit, 0)),
                )
            )
        return [(int(r["id"]), self._row_to_message(r)) for r in rows]

    async def load_page_after(
        self,
        agent_id: str,
        channel: str,
        chat_id: str,
        after_id: int,
        limit: int,
    ) -> list[tuple[int, Message]]:
        filters, params = _build_where_filters(agent_id, channel=channel, chat_id=chat_id)
        async with self._conn() as conn:
            await self._ensure_schema(conn)
            # Las MÁS CERCANAS a ``after_id`` (ASC + LIMIT) y recién después se invierten para
            # listarlas del más nuevo al más viejo, como ``load_page``.
            rows = list(
                await conn.execute_fetchall(
                    f"SELECT id, {_COLS} FROM history WHERE {filters} AND id > ? "
                    "ORDER BY id ASC LIMIT ?",
                    (*params, after_id, max(limit, 0)),
                )
            )
        return [(int(r["id"]), self._row_to_message(r)) for r in reversed(rows)]

    async def load_full(self, agent_id: str) -> list[Message]:
        async with self._conn() as conn:
            await self._ensure_schema(conn)
            rows = await conn.execute_fetchall(
                f"SELECT {_COLS} FROM history WHERE agent_id = ? ORDER BY id ASC",
                (agent_id,),
            )
        return [self._row_to_message(r) for r in rows]

    async def last_row_id(
        self,
        agent_id: str,
        channel: str = "",
        chat_id: str = "",
    ) -> int:
        filters, params = _build_where_filters(agent_id, channel=channel, chat_id=chat_id)
        async with self._conn() as conn:
            await self._ensure_schema(conn)
            rows = list(
                await conn.execute_fetchall(
                    f"SELECT COALESCE(MAX(id), 0) FROM history WHERE {filters}",
                    params,
                )
            )
        return int(rows[0][0])

    async def retention_horizon(
        self,
        agent_id: str,
        channel: str | None = None,
        chat_id: str | None = None,
    ) -> datetime | None:
        filters, params = _build_where_filters(agent_id, channel=channel, chat_id=chat_id)
        async with self._conn() as conn:
            await self._ensure_schema(conn)
            # MAX de los MIN POR SCOPE, no el MIN global: `trim` borra por scope,
            # así que cada conversación tiene su propio horizonte. Con un solo
            # scope ambos coinciden; sobre varios, el MIN global sería el del
            # scope MENOS podado y mentiría sobre los demás — justo el caso real
            # (búsqueda sin chat_id: MIN global mayo, pero el chat del usuario
            # solo llegaba a esa misma mañana). Este valor es el punto desde el
            # cual la cobertura está COMPLETA en todo lo consultado.
            rows = list(
                await conn.execute_fetchall(
                    "SELECT MAX(primero) FROM ("
                    f"  SELECT MIN(created_at) AS primero FROM history WHERE {filters}"
                    "   GROUP BY channel, chat_id"
                    ")",
                    params,
                )
            )
        raw = rows[0][0] if rows else None
        if not raw:
            return None
        try:
            return datetime.fromisoformat(raw)
        except ValueError:
            logger.warning("created_at ilegible en history (%r) — sin horizonte", raw)
            return None

    async def load_user_messages_since(
        self,
        agent_id: str,
        after_id: int,
        channel: str = "",
        chat_id: str = "",
    ) -> tuple[int, list[Message]]:
        # Consulta por rowid monotónico — NUNCA sobre la ventana max_messages:
        # el conteo de users dentro de una ventana deslizante LLENA no crece
        # cuando un mensaje nuevo expulsa a otro del borde, y eso hacía
        # invisible el drainage in-flight en conversaciones largas (bug del
        # "para" ignorado, 2026-07-12).
        #
        # Lo encolado se lee esté donde esté respecto del cursor: puede haber quedado
        # detrás de la respuesta del turno que no llegó a leerlo.
        filters, params = _build_where_filters(agent_id, channel=channel, chat_id=chat_id)
        messages = await self._read_and_mark(
            f"{filters} AND role = 'user' AND (id > ? OR delivery = ?)",
            (*params, after_id, MessageDelivery.QUEUED.value),
        )
        # El cursor nunca retrocede por una fila encolada más vieja.
        return max([after_id, *(m.row_id or 0 for m in messages)]), messages

    async def take_waiting(
        self,
        agent_id: str,
        up_to_id: int,
        channel: str = "",
        chat_id: str = "",
        delivery: MessageDelivery = MessageDelivery.DEPOSITED,
    ) -> list[Message]:
        filters, params = _build_where_filters(agent_id, channel=channel, chat_id=chat_id)
        return await self._read_and_mark(
            f"{filters} AND id <= ? AND delivery = ?",
            (*params, up_to_id, delivery.value),
        )

    async def _read_and_mark(self, where: str, params: tuple) -> list[Message]:
        """Las filas de ``where``, marcadas como leídas en la MISMA transacción.

        Leer y retirar compiten por la fila: ``BEGIN IMMEDIATE`` hace que gane uno solo. Sin
        nada por marcar (lo normal en cada checkpoint) no toma el lock de escritura.
        """
        sql = f"SELECT id, {_COLS} FROM history WHERE {where} ORDER BY id ASC"
        async with self._conn() as conn:
            await self._ensure_schema(conn)
            rows = list(await conn.execute_fetchall(sql, params))
            if any(r["delivery"] for r in rows):
                await conn.execute("BEGIN IMMEDIATE")
                rows = list(await conn.execute_fetchall(sql, params))
                await conn.executemany(
                    "UPDATE history SET delivery = NULL WHERE id = ?",
                    [(r["id"],) for r in rows if r["delivery"]],
                )
                await conn.commit()
        messages = []
        for r in rows:
            message = self._row_to_message(r)
            message.row_id = int(r["id"])
            messages.append(message)
        return messages

    async def withdraw_queued(
        self, agent_id: str, channel: str, chat_id: str, client_message_ids: Sequence[str]
    ) -> list[tuple[int, str]] | None:
        if not client_message_ids:
            return []
        filters, params = _build_where_filters(agent_id, channel=channel, chat_id=chat_id)
        marks = ", ".join("?" for _ in client_message_ids)
        async with self._conn() as conn:
            await self._ensure_schema(conn)
            await conn.execute("BEGIN IMMEDIATE")
            rows = list(
                await conn.execute_fetchall(
                    f"SELECT id, client_message_id, delivery FROM history WHERE {filters} "
                    f"AND client_message_id IN ({marks}) ORDER BY id ASC",
                    (*params, *client_message_ids),
                )
            )
            queued = [
                (int(r["id"]), str(r["client_message_id"]))
                for r in rows
                if r["delivery"] == MessageDelivery.QUEUED.value
            ]
            first = client_message_ids[0]
            if any(r["client_message_id"] == first for r in rows) and all(
                cmid != first for _, cmid in queued
            ):
                await conn.rollback()
                return None
            await conn.executemany("DELETE FROM history WHERE id = ?", [(i,) for i, _ in queued])
            await conn.commit()
        return queued

    async def enrich_queued(self, agent_id: str, message_id: int, content: str) -> bool:
        async with self._conn() as conn:
            await self._ensure_schema(conn)
            cursor = await conn.execute(
                "UPDATE history SET content = ? WHERE agent_id = ? AND id = ? AND delivery = ?",
                (content, agent_id, message_id, MessageDelivery.QUEUED.value),
            )
            await conn.commit()
            return (cursor.rowcount or 0) > 0

    async def last_queued_id(self, agent_id: str, channel: str = "", chat_id: str = "") -> int:
        filters, params = _build_where_filters(agent_id, channel=channel, chat_id=chat_id)
        async with self._conn() as conn:
            await self._ensure_schema(conn)
            rows = list(
                await conn.execute_fetchall(
                    f"SELECT COALESCE(MAX(id), 0) FROM history WHERE {filters} AND delivery = ?",
                    (*params, MessageDelivery.QUEUED.value),
                )
            )
        return int(rows[0][0])

    async def search(
        self,
        agent_id: str,
        query: str | None = None,
        role: str | None = None,
        channel: str | None = None,
        chat_id: str | None = None,
        limit: int = 20,
    ) -> list[Message]:
        # Reusa el builder de filtros base (agent_id obligatorio + channel/chat_id
        # opcionales) y le agrega el filtro de texto y rol propios de la búsqueda.
        filters, params_base = _build_where_filters(agent_id, channel=channel, chat_id=chat_id)
        conditions = [filters]
        params: list = list(params_base)

        if query:
            # Escapamos los comodines para tratar la query como literal: buscar
            # "50%" no debe matchear todo. ESCAPE define el carácter de escape.
            conditions.append("content LIKE ? ESCAPE '\\'")
            params.append(f"%{_escape_like(query)}%")

        if role:
            conditions.append("role = ?")
            params.append(role)
        else:
            # Sin filtro de rol explícito ocultamos el plumbing de tool calls
            # (mensajes role=tool de persist-tool-calls): una búsqueda de texto es
            # para la conversación humana, no para el rastro de herramientas.
            conditions.append("role != ?")
            params.append(Role.TOOL.value)

        where = " AND ".join(conditions)
        async with self._conn() as conn:
            await self._ensure_schema(conn)
            rows = await conn.execute_fetchall(
                f"SELECT {_COLS} FROM history WHERE {where} ORDER BY id DESC LIMIT ?",
                (*params, max(1, limit)),
            )
        # DESC en el SQL → más recientes primero (lo que se quiere en una búsqueda).
        return [self._row_to_message(r) for r in rows]

    async def load_uninfused_by_identity(
        self,
        agent_id: str,
        channels: list[str] | None = None,
        conversation: IdentityScope | None = None,
    ) -> list[PendingBatch]:
        # La identidad efectiva es la de la conversación si la tiene guardada y,
        # si no, la propia conversación (LEFT JOIN + COALESCE).
        cols = ", ".join(f"h.{c.strip()}" for c in _COLS.split(","))
        sql = (
            f"SELECT h.id AS rowid_h, {cols}, "
            "COALESCE(ci.identity_channel, h.channel) AS ident_channel, "
            "COALESCE(ci.identity_chat_id, h.chat_id) AS ident_chat_id "
            "FROM history h LEFT JOIN conversation_identity ci "
            "ON ci.agent_id = h.agent_id AND ci.channel = h.channel AND ci.chat_id = h.chat_id "
            f"WHERE h.agent_id = ? AND h.infused = 0 AND h.{_NOT_QUEUED}"
        )
        params: list = [agent_id]
        # Filtro opcional por canal de la conversación.
        if channels:
            sql += f" AND h.channel IN ({', '.join('?' * len(channels))})"
            params.extend(channels)
        if conversation is not None:
            sql += " AND h.channel = ? AND h.chat_id = ?"
            params.extend([conversation.channel, conversation.chat_id])
        sql += " ORDER BY h.id ASC"

        async with self._conn() as conn:
            await self._ensure_schema(conn)
            rows = list(await conn.execute_fetchall(sql, tuple(params)))

        groups: dict[IdentityScope, tuple[list[int], list[Message]]] = {}
        for r in rows:
            key = IdentityScope(r["ident_channel"], r["ident_chat_id"])
            ids, messages = groups.setdefault(key, ([], []))
            ids.append(int(r["rowid_h"]))
            messages.append(self._row_to_message(r))

        logger.info(
            "load_uninfused_por_identidad: db=%s agent_id=%r channels=%r filas=%d lotes=%d",
            self._db_path,
            agent_id,
            channels,
            len(rows),
            len(groups),
        )
        return [
            PendingBatch(identity=key, ids=tuple(ids), messages=tuple(messages))
            for key, (ids, messages) in groups.items()
        ]

    async def count_uninfused(self, agent_id: str, conversation: IdentityScope) -> int:
        async with self._conn() as conn:
            await self._ensure_schema(conn)
            rows = await conn.execute_fetchall(
                "SELECT COUNT(*) FROM history WHERE agent_id = ? AND channel = ? "
                f"AND chat_id = ? AND infused = 0 AND {_NOT_QUEUED} "
                "AND role IN ('user', 'assistant') AND tool_calls IS NULL",
                (agent_id, conversation.channel, conversation.chat_id),
            )
        return int(list(rows)[0][0])

    async def mark_infused_ids(self, agent_id: str, ids: Sequence[int]) -> int:
        if not ids:
            return 0
        marked = 0
        async with self._conn() as conn:
            await self._ensure_schema(conn)
            # Por tandas: SQLite limita las variables de una sentencia.
            for i in range(0, len(ids), 500):
                batch = list(ids[i : i + 500])
                cursor = await conn.execute(
                    "UPDATE history SET infused = 1 WHERE agent_id = ? AND infused = 0 "
                    f"AND id IN ({', '.join('?' * len(batch))})",
                    (agent_id, *batch),
                )
                marked += cursor.rowcount or 0
            await conn.commit()
        if marked:
            logger.info(
                "Historial de '%s': %d mensaje(s) marcado(s) como infused", agent_id, marked
            )
        return marked

    async def trim(self, agent_id: str, keep_last: int) -> None:
        if keep_last <= 0:
            return
        async with self._conn() as conn:
            await self._ensure_schema(conn)
            # `keep_last` cuenta mensajes CONVERSACIONALES (user + assistant de
            # texto), NO filas. Las filas del rastro protocolar —los `tool` result
            # y el `assistant` que lleva `tool_calls`— se conservan o se borran
            # según el corte, pero nunca consumen el presupuesto.
            #
            # Contar filas crudas hacía que un turno con herramientas valiera
            # tanto como varios turnos de conversación: medido en producción, un
            # scope con 59 filas retenía 19 de tool y solo 10 mensajes del
            # usuario → 7 HORAS de memoria, contra 40-60 días en los scopes sin
            # tools. Con `persist_tool_calls` en `true` por default eso empeora
            # solo (ver `outbound-send-single-owner`).
            #
            # El corte es el id del `keep_last`-ésimo mensaje conversacional más
            # reciente DE SU SCOPE (trim borra por scope: partición por
            # channel, chat_id). Un scope con menos conversación que el
            # presupuesto no tiene corte → la subconsulta da NULL, `id < NULL`
            # es NULL, y no se borra nada. El rastro que sobrevive al corte
            # queda íntegro; si el corte cayera dentro de un grupo protocolar,
            # `normalize_protocol_groups` normaliza al cargar.
            cursor = await conn.execute(
                """
                WITH cortes AS (
                  SELECT channel, chat_id, id AS corte
                  FROM (
                    SELECT id, channel, chat_id,
                           ROW_NUMBER() OVER (
                             PARTITION BY channel, chat_id
                             ORDER BY id DESC
                           ) AS rn
                    FROM history
                    WHERE agent_id = ?
                      AND role IN ('user', 'assistant')
                      AND tool_calls IS NULL
                  )
                  WHERE rn = ?
                )
                DELETE FROM history
                WHERE agent_id = ?
                  AND id < (
                    SELECT corte FROM cortes c
                    WHERE c.channel = history.channel
                      AND c.chat_id = history.chat_id
                  )
                """,
                (agent_id, keep_last, agent_id),
            )
            await conn.commit()
            if cursor.rowcount > 0:
                logger.info(
                    "Historial de '%s' truncado: %d fila(s) borrada(s), "
                    "últimos %d mensajes conversacionales por scope preservados",
                    agent_id,
                    cursor.rowcount,
                    keep_last,
                )

    async def is_user_message(
        self, agent_id: str, channel: str, chat_id: str, message_id: int
    ) -> bool:
        filters, params = _build_where_filters(agent_id, channel=channel, chat_id=chat_id)
        async with self._conn() as conn:
            await self._ensure_schema(conn)
            rows = list(
                await conn.execute_fetchall(
                    f"SELECT 1 FROM history WHERE {filters} AND id = ? AND role = 'user' "
                    "AND origin IS NULL",
                    (*params, message_id),
                )
            )
        return bool(rows)

    async def find_client_message(
        self, agent_id: str, channel: str, chat_id: str, client_message_id: str
    ) -> int | None:
        filters, params = _build_where_filters(agent_id, channel=channel, chat_id=chat_id)
        async with self._conn() as conn:
            await self._ensure_schema(conn)
            rows = list(
                await conn.execute_fetchall(
                    f"SELECT id FROM history WHERE {filters} AND client_message_id = ?",
                    (*params, client_message_id),
                )
            )
        return int(rows[0]["id"]) if rows else None

    async def message_roles(
        self, agent_id: str, channel: str, chat_id: str, message_ids: Sequence[int]
    ) -> dict[int, tuple[Role, str | None]]:
        if not message_ids:
            return {}
        filters, params = _build_where_filters(agent_id, channel=channel, chat_id=chat_id)
        found: dict[int, tuple[Role, str | None]] = {}
        async with self._conn() as conn:
            await self._ensure_schema(conn)
            # De a trozos: SQLite acota las variables de una sentencia.
            for start in range(0, len(message_ids), 500):
                chunk = list(message_ids[start : start + 500])
                marks = ", ".join("?" for _ in chunk)
                rows = await conn.execute_fetchall(
                    f"SELECT id, role, origin FROM history WHERE {filters} AND id IN ({marks})",
                    (*params, *chunk),
                )
                for r in rows:
                    found[int(r["id"])] = (Role(r["role"]), r["origin"])
        return found

    async def delete_message(self, agent_id: str, message_id: int) -> None:
        async with self._conn() as conn:
            await self._ensure_schema(conn)
            await conn.execute(
                "DELETE FROM history WHERE agent_id = ? AND id = ?", (agent_id, message_id)
            )
            await conn.commit()

    async def delete_from(self, agent_id: str, channel: str, chat_id: str, from_id: int) -> int:
        filters, params = _build_where_filters(agent_id, channel=channel, chat_id=chat_id)
        async with self._conn() as conn:
            await self._ensure_schema(conn)
            cursor = await conn.execute(
                f"DELETE FROM history WHERE {filters} AND id >= ?", (*params, from_id)
            )
            await conn.commit()
            return cursor.rowcount

    async def clear(
        self,
        agent_id: str,
        channel: str | None = None,
        chat_id: str | None = None,
    ) -> None:
        async with self._conn() as conn:
            await self._ensure_schema(conn)
            if channel is None and chat_id is None:
                # Limpieza total: history + todos los agent_state del agente.
                await conn.execute("DELETE FROM history WHERE agent_id = ?", (agent_id,))
                await conn.execute("DELETE FROM agent_state WHERE agent_id = ?", (agent_id,))
            else:
                # Limpieza scoped: history + agent_state del scope (channel, chat_id).
                filters, params = _build_where_filters(agent_id, channel=channel, chat_id=chat_id)
                await conn.execute(f"DELETE FROM history WHERE {filters}", params)
                await conn.execute(
                    "DELETE FROM agent_state WHERE agent_id = ? AND channel = ? AND chat_id = ?",
                    (agent_id, channel or "", chat_id or ""),
                )
            await conn.commit()

    async def load_state(
        self,
        agent_id: str,
        channel: str = "",
        chat_id: str = "",
    ) -> ConversationState:
        async with self._conn() as conn:
            await self._ensure_schema(conn)
            async with conn.execute(
                "SELECT state_json FROM agent_state "
                "WHERE agent_id = ? AND channel = ? AND chat_id = ?",
                (agent_id, channel, chat_id),
            ) as cursor:
                row = await cursor.fetchone()

        if row is None:
            return ConversationState()

        try:
            data = json.loads(row["state_json"])
        except (json.JSONDecodeError, TypeError) as exc:
            logger.warning(
                "state_json corrupto para agente '%s' scope=(%r, %r) (%s) — estado vacío",
                agent_id,
                channel,
                chat_id,
                exc,
            )
            return ConversationState()

        sticky_skills = {
            str(k): int(v)
            for k, v in (data.get("sticky_skills") or {}).items()
            if isinstance(v, int) and v > 0
        }
        sticky_tools = {
            str(k): int(v)
            for k, v in (data.get("sticky_tools") or {}).items()
            if isinstance(v, int) and v > 0
        }
        return ConversationState(sticky_skills=sticky_skills, sticky_tools=sticky_tools)

    async def save_state(
        self,
        agent_id: str,
        state: ConversationState,
        channel: str = "",
        chat_id: str = "",
    ) -> None:
        payload = json.dumps(
            {
                "sticky_skills": state.sticky_skills,
                "sticky_tools": state.sticky_tools,
            },
            ensure_ascii=False,
        )
        updated_at = datetime.now(timezone.utc).isoformat()
        async with self._conn() as conn:
            await self._ensure_schema(conn)
            await conn.execute(
                "INSERT INTO agent_state (agent_id, channel, chat_id, state_json, updated_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(agent_id, channel, chat_id) DO UPDATE SET "
                "state_json = excluded.state_json, updated_at = excluded.updated_at",
                (agent_id, channel, chat_id, payload, updated_at),
            )
            await conn.commit()

    async def load_identity(
        self,
        agent_id: str,
        channel: str,
        chat_id: str,
    ) -> IdentityScope | None:
        async with self._conn() as conn:
            await self._ensure_schema(conn)
            async with conn.execute(
                "SELECT identity_channel, identity_chat_id FROM conversation_identity "
                "WHERE agent_id = ? AND channel = ? AND chat_id = ?",
                (agent_id, channel, chat_id),
            ) as cursor:
                row = await cursor.fetchone()
        if row is None:
            return None
        return IdentityScope(row["identity_channel"], row["identity_chat_id"])

    async def save_identity(
        self,
        agent_id: str,
        conversation: IdentityScope,
        identity: IdentityScope,
    ) -> None:
        async with self._conn() as conn:
            await self._ensure_schema(conn)
            await conn.execute(
                "INSERT INTO conversation_identity "
                "(agent_id, channel, chat_id, identity_channel, identity_chat_id) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(agent_id, channel, chat_id) DO UPDATE SET "
                "identity_channel = excluded.identity_channel, "
                "identity_chat_id = excluded.identity_chat_id",
                (agent_id, conversation.channel, conversation.chat_id, *identity),
            )
            await conn.commit()

    async def load_instructions(self, agent_id: str, conversation: IdentityScope) -> str:
        async with self._conn() as conn:
            await self._ensure_schema(conn)
            async with conn.execute(
                "SELECT text FROM conversation_instructions "
                "WHERE agent_id = ? AND channel = ? AND chat_id = ?",
                (agent_id, *conversation),
            ) as cursor:
                row = await cursor.fetchone()
        return row["text"] if row else ""

    async def save_instructions(
        self,
        agent_id: str,
        conversation: IdentityScope,
        text: str,
        *,
        only_if_absent: bool = False,
    ) -> None:
        if not conversation.channel or not conversation.chat_id:
            raise ValueError("Las instrucciones necesitan una conversación con canal y chat.")
        clean = clean_instructions(text)
        on_conflict = "NOTHING" if only_if_absent else "UPDATE SET text = excluded.text"
        async with self._conn() as conn:
            await self._ensure_schema(conn)
            if clean:
                await conn.execute(
                    "INSERT INTO conversation_instructions (agent_id, channel, chat_id, text) "
                    "VALUES (?, ?, ?, ?) "
                    f"ON CONFLICT(agent_id, channel, chat_id) DO {on_conflict}",
                    (agent_id, *conversation, clean),
                )
            elif not only_if_absent:
                await conn.execute(
                    "DELETE FROM conversation_instructions "
                    "WHERE agent_id = ? AND channel = ? AND chat_id = ?",
                    (agent_id, *conversation),
                )
            await conn.commit()

    def _row_to_message(self, row: aiosqlite.Row) -> Message:
        # ``channel``/``chat_id`` pueden no estar presentes en el SELECT (algunas
        # queries internas no los pidan). Defensivo contra eso.
        try:
            channel = row["channel"]
        except (KeyError, IndexError):
            channel = None
        try:
            chat_id = row["chat_id"]
        except (KeyError, IndexError):
            chat_id = None
        # Columnas de persist-tool-calls: NULL en filas viejas / mensajes de texto.
        # Defensivo contra SELECTs internos que no las pidan (mismo criterio que
        # channel/chat_id). ``tool_calls`` se deserializa de JSON a list[dict].
        try:
            tool_calls_raw = row["tool_calls"]
        except (KeyError, IndexError):
            tool_calls_raw = None
        try:
            tool_call_id = row["tool_call_id"]
        except (KeyError, IndexError):
            tool_call_id = None
        try:
            origin_raw = row["origin"]
        except (KeyError, IndexError):
            origin_raw = None
        try:
            client_message_id = row["client_message_id"]
        except (KeyError, IndexError):
            client_message_id = None
        try:
            tool_ok = row["tool_ok"]
        except (KeyError, IndexError):
            tool_ok = None
        try:
            delivery_raw = row["delivery"]
        except (KeyError, IndexError):
            delivery_raw = None
        tool_calls = None
        if tool_calls_raw:
            try:
                tool_calls = json.loads(tool_calls_raw)
            except (json.JSONDecodeError, TypeError):
                logger.warning("tool_calls corrupto en history (role=%s) — ignorado", row["role"])
        return Message(
            role=Role(row["role"]),
            content=row["content"],
            timestamp=datetime.fromisoformat(row["created_at"]),
            channel=channel,
            chat_id=chat_id,
            tool_calls=tool_calls,
            tool_call_id=tool_call_id,
            origin=MessageOrigin(origin_raw) if origin_raw else None,
            client_message_id=client_message_id,
            tool_ok=None if tool_ok is None else bool(tool_ok),
            delivery=MessageDelivery(delivery_raw) if delivery_raw else None,
        )
