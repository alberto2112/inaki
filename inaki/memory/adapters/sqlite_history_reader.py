"""Lector de SOLO LECTURA de los historiales, para mirarlos desde la terminal.

No reusa ``SQLiteHistoryStore`` porque cada lectura suya pasa por ``_ensure_schema``, que
escribe. Acá la conexión se abre con ``mode=ro``: no crea el fichero, no migra una base vieja
y puede leer con el daemon corriendo.

Lee varios ficheros a la vez (cada agente puede tener el suyo), así que ordena por FECHA: los
ids de dos bases no son comparables.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path

from inaki.shared.message import Role
from inaki.shared.text import excerpt_of, fold

CONVERSATION_ROLES = (Role.USER, Role.ASSISTANT)

_QUERY = """
SELECT id, agent_id, channel, chat_id, role, origin, created_at, content
FROM history WHERE {where} ORDER BY id {order}
"""


class HistoryReadError(Exception):
    """Una base de historial existe pero no se puede leer."""

    def __init__(self, path: Path, cause: Exception) -> None:
        super().__init__(f"no pude leer el historial {path}: {cause}")


@dataclass(frozen=True)
class HistoryFilter:
    """Qué conversaciones mirar; ``None`` = todas."""

    agent_id: str | None = None
    channel: str | None = None
    chat_id: str | None = None
    role: Role | None = None

    def where(self) -> tuple[str, list[str]]:
        roles = (self.role,) if self.role else CONVERSATION_ROLES
        # El rastro de tools queda afuera: filas `tool` y pedidos sin texto.
        conditions = [f"role IN ({','.join('?' * len(roles))})", "trim(content) <> ''"]
        params = [r.value for r in roles]
        for column in ("agent_id", "channel", "chat_id"):
            value = getattr(self, column)
            if value is not None:
                conditions.append(f"{column} = ?")
                params.append(value)
        return " AND ".join(conditions), params


@dataclass(frozen=True)
class HistoryEntry:
    row_id: int
    agent_id: str
    channel: str
    chat_id: str
    role: str
    origin: str | None
    """Quién lo generó si no lo escribió la persona (``scheduler``, ``background``)."""
    timestamp: datetime
    content: str


@dataclass(frozen=True)
class HistoryMatch:
    entry: HistoryEntry
    excerpt: str


class SqliteHistoryReader:
    def __init__(self, paths: Sequence[str | Path]) -> None:
        self._paths = tuple(dict.fromkeys(Path(p) for p in paths))

    def search(
        self, text: str, where: HistoryFilter, *, limit: int
    ) -> tuple[list[HistoryMatch], bool]:
        """Los ``limit`` mensajes más nuevos que contienen ``text``, y si quedaron más."""
        needle = fold(text.strip())
        if not needle:
            raise ValueError("el texto a buscar está vacío.")
        found: list[HistoryMatch] = []
        for path in self._paths:
            matches = (
                HistoryMatch(entry, excerpt)
                for entry in self._read(path, where, newest_first=True)
                if (excerpt := excerpt_of(entry.content, needle)) is not None
            )
            found.extend(islice(matches, limit + 1))
        found.sort(key=lambda m: m.entry.timestamp, reverse=True)
        return found[:limit], len(found) > limit

    def last(self, where: HistoryFilter, *, limit: int) -> list[HistoryEntry]:
        """Los últimos ``limit`` mensajes, en orden cronológico."""
        entries: list[HistoryEntry] = []
        for path in self._paths:
            entries.extend(islice(self._read(path, where, newest_first=True), limit))
        entries.reverse()  # el sort es estable: a igual fecha queda el orden de escritura
        entries.sort(key=lambda e: e.timestamp)
        return entries[-limit:]

    def conversations(self, where: HistoryFilter) -> list[tuple[str, str]]:
        """Los ``(agent_id, channel)`` distintos que cumplen el filtro."""
        condition, params = where.where()
        found: set[tuple[str, str]] = set()
        for path in self._paths:
            query = f"SELECT DISTINCT agent_id, channel FROM history WHERE {condition}"
            found.update((r["agent_id"], r["channel"]) for r in self._rows(path, query, params))
        return sorted(found)

    def export(
        self,
        where: HistoryFilter,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[HistoryEntry]:
        """Todos los mensajes del filtro entre las dos fechas (incluidas), en orden."""
        entries = [
            entry
            for path in self._paths
            for entry in self._read(path, where, newest_first=False)
            if (since is None or entry.timestamp >= since)
            and (until is None or entry.timestamp <= until)
        ]
        entries.sort(key=lambda e: e.timestamp)
        return entries

    def _read(
        self, path: Path, where: HistoryFilter, *, newest_first: bool
    ) -> Iterator[HistoryEntry]:
        condition, params = where.where()
        query = _QUERY.format(where=condition, order="DESC" if newest_first else "ASC")
        for row in self._rows(path, query, params):
            yield HistoryEntry(
                row_id=row["id"],
                agent_id=row["agent_id"],
                channel=row["channel"],
                chat_id=row["chat_id"],
                role=row["role"],
                origin=row["origin"],
                timestamp=_timestamp(path, row),
                content=row["content"],
            )

    @staticmethod
    def _rows(path: Path, query: str, params: Sequence[str]) -> Iterator[sqlite3.Row]:
        if not path.is_file():
            return
        try:
            with closing(sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True)) as conn:
                conn.row_factory = sqlite3.Row
                yield from conn.execute(query, params)
        except sqlite3.Error as exc:
            raise HistoryReadError(path, exc) from exc


def _timestamp(path: Path, row: sqlite3.Row) -> datetime:
    try:
        moment = datetime.fromisoformat(row["created_at"])
    except ValueError as exc:
        raise HistoryReadError(path, exc) from exc
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
