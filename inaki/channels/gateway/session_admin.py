"""Vista de operador de TODAS las sesiones del gateway: crear, listar, buscar, mostrar y marcar.

A diferencia de ``SessionService`` (la API de UN usuario autenticado), acá no hay dueño que
filtrar: la usa el CLI ``inaki sessions``, que corre en la máquina y sin daemon. Crear y marcar
pasan igual por ``SessionService``, así el evento durable queda guardado; repartirlo a una app
conectada solo puede hacerlo el daemon.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass

from inaki.channels.gateway.auth import CHANNEL
from inaki.channels.gateway.instructions import SessionInstructions
from inaki.channels.gateway.ports import PaginableHistory
from inaki.channels.gateway.service import SessionNotFoundError, SessionService, clean_title
from inaki.channels.gateway.sessions import Session, SqliteSessions
from inaki.shared.message import Message, Role
from inaki.shared.text import excerpt_of, fold

logger = logging.getLogger(__name__)

PAGE_SIZE = 200
"""Filas de historial por lectura."""

_ID_PREFIX = re.compile(r"[0-9a-f]+")


class UnknownSessionError(Exception):
    """Ningún ``session_id`` empieza por ese texto."""

    def __init__(self, prefix: str) -> None:
        super().__init__(f"No hay ninguna sesión '{prefix}'.")


class AmbiguousSessionError(Exception):
    """El prefijo corresponde a más de una sesión."""

    def __init__(self, prefix: str, candidates: Sequence[Session]) -> None:
        super().__init__(f"El prefijo '{prefix}' es ambiguo: {len(candidates)} sesiones.")
        self.candidates = tuple(candidates)


@dataclass(frozen=True)
class SessionRow:
    session: Session
    unread: int
    excerpt: str | None = None
    """Fragmento del mensaje que coincidió en una búsqueda; ``None`` si fue solo el título."""


@dataclass(frozen=True)
class SessionPage:
    rows: tuple[SessionRow, ...]
    total: int
    """Cuántas sesiones cumplen los filtros, antes de aplicar el límite."""
    unsearched_agents: tuple[str, ...] = ()
    """Agentes cuyos mensajes no se pudieron consultar: de ellos solo se miró el título."""


@dataclass(frozen=True)
class SessionDetail:
    row: SessionRow
    messages: tuple[tuple[int, Message], ...] | None
    """Los últimos visibles, en orden cronológico; ``None`` = no se pudo leer el historial."""
    truncated: bool = False


@dataclass(frozen=True)
class MarkResult:
    session: Session
    changed: bool


def _visible(message: Message) -> bool:
    """Lo que la app muestra como conversación: ni rastro de tools ni prompts del sistema."""
    return (
        message.role in (Role.USER, Role.ASSISTANT)
        and message.origin is None
        and bool(message.content.strip())
    )


class SessionAdmin:
    def __init__(
        self,
        sessions: SqliteSessions,
        service: SessionService,
        histories: Mapping[str, PaginableHistory],
    ) -> None:
        self._sessions = sessions
        self._service = service
        self._histories = histories
        self._instructions = SessionInstructions(sessions, histories)

    async def create(self, user_id: str, agent_id: str, title: str | None = None) -> SessionRow:
        """Sesión nueva. El llamador ya validó el usuario, el agente y su permiso."""
        if title is not None:
            title = clean_title(title)
        return SessionRow(await self._service.create(user_id, agent_id, title), unread=0)

    async def list_items(
        self, *, user_id: str | None = None, unread_only: bool = False, limit: int
    ) -> SessionPage:
        """Sesiones de todos los usuarios (o de uno), de la más reciente a la más vieja."""
        rows = await self._rows(await self._sessions.list_all(user_id))
        if unread_only:
            rows = [r for r in rows if r.unread > 0]
        return SessionPage(tuple(rows[:limit]), len(rows))

    async def find(self, text: str, *, user_id: str | None = None, limit: int) -> SessionPage:
        """Sesiones con ``texto`` en el título o en un mensaje visible."""
        needle = fold(text.strip())
        if not needle:
            raise ValueError("El texto a buscar está vacío.")
        found: list[SessionRow] = []
        unsearched: set[str] = set()
        for row in await self._rows(await self._sessions.list_all(user_id)):
            session = row.session
            excerpt = None
            if session.agent_id not in unsearched:
                try:
                    excerpt = await self._find_in_messages(session, needle)
                except _HistoryUnavailable:
                    unsearched.add(session.agent_id)
            if excerpt is not None or needle in fold(session.title or ""):
                found.append(SessionRow(session, row.unread, excerpt))
        return SessionPage(tuple(found[:limit]), len(found), tuple(sorted(unsearched)))

    async def show(self, prefix: str, *, limit: int) -> SessionDetail:
        session = await self._resolve(prefix)
        [row] = await self._rows([session])
        messages: list[tuple[int, Message]] = []
        try:
            async for item in self._visible_messages(session):
                messages.append(item)
                if len(messages) > limit:
                    break
        except _HistoryUnavailable:
            return SessionDetail(row, None)
        return SessionDetail(row, tuple(reversed(messages[:limit])), len(messages) > limit)

    async def mark(self, prefixes: Sequence[str], *, unread: bool) -> list[MarkResult]:
        """Fija el estado de cada sesión. Resuelve todos los ids ANTES de escribir ninguno."""
        resolved = [await self._resolve(p) for p in prefixes]
        unique = list({s.session_id: s for s in resolved}.values())
        results = []
        for row in await self._rows(unique):
            session = row.session
            changed = (row.unread > 0) != unread
            if changed:
                try:
                    await self._service.set_unread(session.user_id, session.session_id, unread)
                except SessionNotFoundError:  # se borró entre medias
                    raise UnknownSessionError(session.session_id) from None
            results.append(MarkResult(session, changed))
        return results

    async def instructions(self, prefix: str) -> tuple[Session, str]:
        session = await self._resolve(prefix)
        self._require_history(session)
        return session, await self._instructions.load(session)

    async def set_instructions(self, prefix: str, text: str) -> tuple[Session, str]:
        """Fija las instrucciones de la sesión (``""`` las borra); valen desde el turno siguiente."""
        session = await self._resolve(prefix)
        self._require_history(session)
        try:
            return session, await self._instructions.save(session, text)
        except SessionNotFoundError:  # se borró entre medias
            raise UnknownSessionError(session.session_id) from None

    def _require_history(self, session: Session) -> None:
        if session.agent_id not in self._histories:
            raise ValueError(
                f"no hay historial del agente '{session.agent_id}', que es donde se guardan."
            )

    async def _resolve(self, prefix: str) -> Session:
        clean = prefix.strip().lower()
        candidates = (
            await self._sessions.find_by_prefix(clean) if _ID_PREFIX.fullmatch(clean) else []
        )
        if not candidates:
            raise UnknownSessionError(prefix)
        if len(candidates) > 1:
            raise AmbiguousSessionError(prefix, candidates)
        return candidates[0]

    async def _rows(self, sessions: Sequence[Session]) -> list[SessionRow]:
        unread = {u: await self._sessions.unread_items(u) for u in {s.user_id for s in sessions}}
        return [SessionRow(s, unread[s.user_id].get(s.session_id, 0)) for s in sessions]

    async def _find_in_messages(self, session: Session, needle: str) -> str | None:
        async for _, message in self._visible_messages(session):
            excerpt = excerpt_of(message.content, needle)
            if excerpt is not None:
                return excerpt
        return None

    async def _visible_messages(self, session: Session) -> AsyncIterator[tuple[int, Message]]:
        """Los mensajes visibles de la sesión, del más nuevo al más viejo."""
        history = self._histories.get(session.agent_id)
        if history is None:
            raise _HistoryUnavailable
        before: int | None = None
        while True:
            try:
                page = await history.load_page(
                    session.agent_id, CHANNEL, session.session_id, before, PAGE_SIZE
                )
            except (sqlite3.Error, OSError) as exc:
                logger.warning(
                    "No se pudo leer el historial del agente %s (%s)", session.agent_id, exc
                )
                raise _HistoryUnavailable from exc
            for item in page:
                if _visible(item[1]):
                    yield item
            if len(page) < PAGE_SIZE:
                return
            before = page[-1][0]


class _HistoryUnavailable(Exception):
    """El historial del agente no existe o no se puede leer."""
