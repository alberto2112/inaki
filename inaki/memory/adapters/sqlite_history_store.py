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
  agent_state — una fila por agente con el estado conversacional (sticky TTLs)
                serializado en JSON.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncIterator

import aiosqlite

from inaki.kernel.domain.conversation_state import ConversationState
from inaki.kernel.ports.history_port import (
    IHistoryStore,
    LotePendiente,
    ToolOutputArchive,
)
from inaki.shared.identity import IdentityScope
from inaki.shared.message import Message, Role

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
    full_content TEXT
);
"""

# Roles que SÍ se persisten. TOOL entra con persist-tool-calls; el resto
# (SYSTEM, TOOL_RESULT) nunca toca la DB.
_PERSISTED_ROLES = (Role.USER, Role.ASSISTANT, Role.TOOL)

# Lista de columnas de los SELECT de mensajes (incluye las de persist-tool-calls).
# `full_content` queda AFUERA a propósito: el contexto del LLM solo ve el content
# truncado; el completo sale únicamente por `get_tool_output`.
_COLS = "role, content, created_at, channel, chat_id, tool_calls, tool_call_id"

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
    condiciones = ["agent_id = ?"]
    params: list = [agent_id]

    if channel is not None:
        condiciones.append("channel = ?")
        params.append(channel)

    if chat_id is not None:
        condiciones.append("chat_id = ?")
        params.append(chat_id)

    return " AND ".join(condiciones), tuple(params)


def _drop_orphan_tool_messages(messages: list[Message]) -> list[Message]:
    """Normaliza los grupos protocolares assistant+tool_calls ↔ tool results
    de la ventana cargada para que el provider nunca reciba un grupo roto (400).

    Tres garantías (OpenAI y Anthropic exigen que cada ``tool_call_id`` del
    assistant tenga su tool result emparejado, contiguo y completo):

    1. **Tool huérfano** (su assistant quedó fuera de la ventana ``max_messages``
       o lo borró un ``trim``) → se descarta.
    2. **Grupo incompleto** (assistant con tool_calls cuyos results FALTAN —
       típico: crash del daemon a mitad de un batch con persistencia
       incremental) → se descarta el assistant Y sus results parciales.
    3. **Mensajes intercalados dentro de un grupo** → se REUBICAN inmediatamente
       después del grupo completo. Dos escritores concurrentes los producen:
       ``role=user`` (in-flight injection: el inbound adapter persistió un
       mensaje del usuario mientras las tools del batch corrían) y ``role=
       assistant`` SIN tool_calls (un adapter outbound que persiste su propio
       envío desde DENTRO de la tool, ej. ``TelegramChannelOutbound``).
       Reubicarlos coincide con lo que el LLM vio en vivo (el drain los presenta
       tras el batch) y respeta la contigüidad que exigen los providers.

       Sin esto, el intercalado rompía el grupo y se perdía el rastro ENTERO de
       la tool call (assistant + results), dejando al agente amnésico de su
       propia acción — reenviaba ficheros ya enviados y negaba haberlos enviado
       (ver nota de migración ``outbound-send-single-owner`` en CLAUDE.md).

    Un assistant CON tool_calls sí corta el escaneo: abre un grupo nuevo, no es
    un intercalado.

    Escaneo lineal por grupos. Sin mensajes ``role=tool`` ni assistants con
    tool_calls, devuelve la lista tal cual (flag persist-tool-calls apagado).
    """
    result: list[Message] = []
    i = 0
    n = len(messages)
    while i < n:
        m = messages[i]
        if m.role == Role.ASSISTANT and m.tool_calls:
            expected = {tc.get("id", "") for tc in m.tool_calls}
            group_tools: list[Message] = []
            deferred: list[Message] = []  # mensajes intercalados dentro del grupo
            j = i + 1
            while j < n and expected:
                nxt = messages[j]
                if nxt.role == Role.TOOL and nxt.tool_call_id in expected:
                    group_tools.append(nxt)
                    expected.discard(nxt.tool_call_id)
                    j += 1
                    continue
                if nxt.role == Role.USER or (nxt.role == Role.ASSISTANT and not nxt.tool_calls):
                    deferred.append(nxt)
                    j += 1
                    continue
                break  # assistant CON tool_calls o un tool ajeno → el grupo quedó trunco
            if expected:
                # Grupo incompleto: drop assistant + results parciales; los
                # intercalados se conservan (contenido real que el usuario vio,
                # ajeno al grupo roto).
                result.extend(deferred)
            else:
                result.append(m)
                result.extend(group_tools)
                result.extend(deferred)
            i = j
            continue
        if m.role == Role.TOOL:
            # Huérfano top-level (su assistant quedó fuera de la ventana).
            i += 1
            continue
        result.append(m)
        i += 1
    return result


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
        await self._ensure_history_columns(conn)
        await conn.execute(_CREATE_INDEX)
        await conn.execute(_CREATE_INFUSED_INDEX)
        await conn.execute(_CREATE_CHANNEL_CHAT_INDEX)
        await conn.execute(_CREATE_FULL_REF_INDEX)
        await self._ensure_agent_state_schema(conn)
        await conn.execute(_CREATE_IDENTITY_TABLE)
        await conn.commit()

    async def _ensure_history_columns(self, conn: aiosqlite.Connection) -> None:
        """Migra en caliente la tabla ``history`` agregando las columnas del feature
        persist-tool-calls (``tool_calls``, ``tool_call_id``) y las del output
        completo archivado (``full_ref``, ``full_content``) si faltan.

        Idempotente: detecta las columnas existentes vía ``PRAGMA table_info`` y
        solo aplica el ``ALTER TABLE ADD COLUMN`` de las que falten. Las DBs
        creadas por ``_CREATE_TABLE`` ya las traen; solo las viejas necesitan el
        ALTER. Las filas preexistentes quedan con ``NULL`` (mensajes de texto).
        """
        rows = await conn.execute_fetchall("PRAGMA table_info(history)")
        existing = {r["name"] for r in rows}
        for column in ("tool_calls", "tool_call_id", "full_ref", "full_content"):
            if column not in existing:
                await conn.execute(f"ALTER TABLE history ADD COLUMN {column} TEXT")
                logger.info("Migración history: columna '%s' agregada", column)

    async def _ensure_agent_state_schema(self, conn: aiosqlite.Connection) -> None:
        """Crea o migra la tabla agent_state al schema scoped por (channel, chat_id).

        Detecta la versión legacy (PK = agent_id solo, sin columnas channel/chat_id)
        y la migra en caliente sin pérdida de datos — el estado existente se preserva
        como scope (agent_id, '', '') para mantener compatibilidad.
        """
        rows = await conn.execute_fetchall("PRAGMA table_info(agent_state)")
        column_names = {r["name"] for r in rows}

        if not rows:
            # Tabla no existe aún → CREATE la nueva directamente.
            await conn.execute(_CREATE_STATE_TABLE)
            return

        if "channel" in column_names:
            # Ya tiene el schema nuevo, nada que hacer.
            return

        # Schema legacy detectado: migrar preservando los registros existentes.
        logger.info("Migrando agent_state al schema scoped (channel, chat_id, updated_at)…")
        await conn.execute("ALTER TABLE agent_state RENAME TO agent_state_legacy")
        await conn.execute(_CREATE_STATE_TABLE)
        await conn.execute(
            """
            INSERT OR IGNORE INTO agent_state (agent_id, channel, chat_id, state_json, updated_at)
            SELECT agent_id, '', '', state_json, datetime('now')
            FROM agent_state_legacy
            """
        )
        await conn.execute("DROP TABLE agent_state_legacy")
        logger.info("Migración agent_state completada.")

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
                "tool_call_id, full_ref, full_content) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
    ) -> list[Message]:
        filtros, params = _build_where_filters(agent_id, channel=channel, chat_id=chat_id)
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
                # intercalado), `_drop_orphan_tool_messages` lo normaliza abajo.
                rows = list(
                    await conn.execute_fetchall(
                        f"SELECT {_COLS} FROM history WHERE {filtros} AND id >= COALESCE(("
                        f"  SELECT id FROM history WHERE {filtros}"
                        "   AND role IN ('user', 'assistant') AND tool_calls IS NULL"
                        "   ORDER BY id DESC LIMIT 1 OFFSET ?"
                        "), 0) ORDER BY id ASC",
                        (*params, *params, self._max_n - 1),
                    )
                )
            else:
                rows = list(
                    await conn.execute_fetchall(
                        f"SELECT {_COLS} FROM history WHERE {filtros} ORDER BY id ASC",
                        params,
                    )
                )
            msgs = [self._row_to_message(r) for r in rows]
        return _drop_orphan_tool_messages(msgs)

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
        filtros, params = _build_where_filters(agent_id, channel=channel, chat_id=chat_id)
        async with self._conn() as conn:
            await self._ensure_schema(conn)
            rows = list(
                await conn.execute_fetchall(
                    f"SELECT COALESCE(MAX(id), 0) FROM history WHERE {filtros}",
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
        filtros, params = _build_where_filters(agent_id, channel=channel, chat_id=chat_id)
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
                    f"  SELECT MIN(created_at) AS primero FROM history WHERE {filtros}"
                    "   GROUP BY channel, chat_id"
                    ")",
                    params,
                )
            )
        crudo = rows[0][0] if rows else None
        if not crudo:
            return None
        try:
            return datetime.fromisoformat(crudo)
        except ValueError:
            logger.warning("created_at ilegible en history (%r) — sin horizonte", crudo)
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
        filtros, params = _build_where_filters(agent_id, channel=channel, chat_id=chat_id)
        async with self._conn() as conn:
            await self._ensure_schema(conn)
            rows = list(
                await conn.execute_fetchall(
                    f"SELECT id, {_COLS} FROM history WHERE {filtros} "
                    "AND role = 'user' AND id > ? ORDER BY id ASC",
                    (*params, after_id),
                )
            )
        if not rows:
            return after_id, []
        return int(rows[-1]["id"]), [self._row_to_message(r) for r in rows]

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
        filtros, params_base = _build_where_filters(agent_id, channel=channel, chat_id=chat_id)
        condiciones = [filtros]
        params: list = list(params_base)

        if query:
            # Escapamos los comodines para tratar la query como literal: buscar
            # "50%" no debe matchear todo. ESCAPE define el carácter de escape.
            condiciones.append("content LIKE ? ESCAPE '\\'")
            params.append(f"%{_escape_like(query)}%")

        if role:
            condiciones.append("role = ?")
            params.append(role)
        else:
            # Sin filtro de rol explícito ocultamos el plumbing de tool calls
            # (mensajes role=tool de persist-tool-calls): una búsqueda de texto es
            # para la conversación humana, no para el rastro de herramientas.
            condiciones.append("role != ?")
            params.append(Role.TOOL.value)

        where = " AND ".join(condiciones)
        async with self._conn() as conn:
            await self._ensure_schema(conn)
            rows = await conn.execute_fetchall(
                f"SELECT {_COLS} FROM history WHERE {where} ORDER BY id DESC LIMIT ?",
                (*params, max(1, limit)),
            )
        # DESC en el SQL → más recientes primero (lo que se quiere en una búsqueda).
        return [self._row_to_message(r) for r in rows]

    async def load_uninfused_por_identidad(
        self,
        agent_id: str,
        channels: list[str] | None = None,
    ) -> list[LotePendiente]:
        # La identidad efectiva es la de la conversación si la tiene guardada y,
        # si no, la propia conversación (LEFT JOIN + COALESCE).
        cols = ", ".join(f"h.{c.strip()}" for c in _COLS.split(","))
        sql = (
            f"SELECT h.id AS rowid_h, {cols}, "
            "COALESCE(ci.identity_channel, h.channel) AS ident_channel, "
            "COALESCE(ci.identity_chat_id, h.chat_id) AS ident_chat_id "
            "FROM history h LEFT JOIN conversation_identity ci "
            "ON ci.agent_id = h.agent_id AND ci.channel = h.channel AND ci.chat_id = h.chat_id "
            "WHERE h.agent_id = ? AND h.infused = 0"
        )
        params: list = [agent_id]
        # Filtro opcional por canal de la conversación.
        if channels:
            sql += f" AND h.channel IN ({', '.join('?' * len(channels))})"
            params.extend(channels)
        sql += " ORDER BY h.id ASC"

        async with self._conn() as conn:
            await self._ensure_schema(conn)
            rows = list(await conn.execute_fetchall(sql, tuple(params)))

        grupos: dict[IdentityScope, tuple[list[int], list[Message]]] = {}
        for r in rows:
            clave = IdentityScope(r["ident_channel"], r["ident_chat_id"])
            ids, mensajes = grupos.setdefault(clave, ([], []))
            ids.append(int(r["rowid_h"]))
            mensajes.append(self._row_to_message(r))

        logger.info(
            "load_uninfused_por_identidad: db=%s agent_id=%r channels=%r filas=%d lotes=%d",
            self._db_path,
            agent_id,
            channels,
            len(rows),
            len(grupos),
        )
        return [
            LotePendiente(identidad=clave, ids=tuple(ids), mensajes=tuple(mensajes))
            for clave, (ids, mensajes) in grupos.items()
        ]

    async def mark_infused_ids(self, agent_id: str, ids: Sequence[int]) -> int:
        if not ids:
            return 0
        marcadas = 0
        async with self._conn() as conn:
            await self._ensure_schema(conn)
            # Por tandas: SQLite limita las variables de una sentencia.
            for i in range(0, len(ids), 500):
                tanda = list(ids[i : i + 500])
                cursor = await conn.execute(
                    "UPDATE history SET infused = 1 WHERE agent_id = ? AND infused = 0 "
                    f"AND id IN ({', '.join('?' * len(tanda))})",
                    (agent_id, *tanda),
                )
                marcadas += cursor.rowcount or 0
            await conn.commit()
        if marcadas:
            logger.info(
                "Historial de '%s': %d mensaje(s) marcado(s) como infused", agent_id, marcadas
            )
        return marcadas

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
            # `_drop_orphan_tool_messages` normaliza al cargar.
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
                filtros, params = _build_where_filters(agent_id, channel=channel, chat_id=chat_id)
                await conn.execute(f"DELETE FROM history WHERE {filtros}", params)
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
        conversacion: IdentityScope,
        identidad: IdentityScope,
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
                (agent_id, conversacion.channel, conversacion.chat_id, *identidad),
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
        )
