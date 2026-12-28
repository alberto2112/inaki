"""Vista de operador de los recuerdos de TODOS los agentes: listar, buscar, ver y borrar.

La usa el CLI ``inaki memory``. Consulta agente por agente y une después: el fichero es
compartido, y filtrar tras el corte de top-k dejaría fuera los recuerdos pedidos
(``busqueda-de-memoria-por-scope``).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

from inaki.kernel.domain.memory import MemoryEntry
from inaki.kernel.ports.embedding_port import IEmbeddingProvider
from inaki.kernel.ports.memory_port import IMemoryRepository
from inaki.memory.use_cases.digest import DigestWriter
from inaki.shared.identity import USER_CHANNEL


@dataclass(frozen=True)
class AgentMemories:
    """Lo que hace falta de UN agente. Los que comparten fichero comparten ``repo``."""

    agent_id: str
    repo: IMemoryRepository
    digest: DigestWriter
    embedder: Callable[[], IEmbeddingProvider]
    """Se llama solo al buscar: cargar el modelo es lento y listar no lo necesita."""


@dataclass(frozen=True)
class DeletedMemory:
    entry: MemoryEntry
    already_deleted: bool = False
    digest_updated: bool = True
    """``False``: el recuerdo está borrado, pero sigue en el digest que lee el agente."""


class MemoryAdmin:
    def __init__(self, agents: Sequence[AgentMemories]) -> None:
        self._agents = tuple(agents)

    async def list_items(self, *, user: str | None = None, limit: int) -> list[MemoryEntry]:
        """Del más nuevo al más viejo; ``user`` = solo los de esa persona."""
        channel, chat_id = _scope(user)
        entries = [
            entry
            for agent in self._agents
            for entry in await agent.repo.get_recent(
                limit, agent_id=agent.agent_id, channel=channel, chat_id=chat_id
            )
        ]
        entries.sort(key=lambda e: utc(e.created_at), reverse=True)
        return entries[:limit]

    async def search(
        self, text: str, *, user: str | None = None, limit: int
    ) -> list[tuple[MemoryEntry, float]]:
        """Los más parecidos por significado, con su similitud (coseno)."""
        if not text.strip():
            raise ValueError("el texto a buscar está vacío.")
        channel, chat_id = _scope(user)
        vectors: dict[int, list[float]] = {}
        found: list[tuple[MemoryEntry, float]] = []
        for agent in self._agents:
            embedder = agent.embedder()
            if id(embedder) not in vectors:  # mismo modelo, mismo vector
                vectors[id(embedder)] = await embedder.embed_query(text)
            found += await agent.repo.search_with_scores(
                vectors[id(embedder)],
                top_k=limit,
                agent_id=agent.agent_id,
                channel=channel,
                chat_id=chat_id,
            )
        found.sort(key=lambda item: item[1], reverse=True)
        return found[:limit]

    async def get(self, memory_id: str) -> MemoryEntry | None:
        """El recuerdo con ese id exacto, aunque esté borrado."""
        located = await self._locate(memory_id)
        return located[1] if located else None

    async def delete(self, memory_id: str) -> DeletedMemory | None:
        """Borrado lógico, y regenera el digest del agente dueño. ``None`` = no existe."""
        located = await self._locate(memory_id)
        if located is None:
            return None
        repo, entry = located
        deleted = await repo.delete(memory_id)
        updated = True
        # También si ya estaba borrado: repetir el comando repara un digest que falló.
        for agent in self._agents:
            if agent.agent_id == entry.agent_id:
                updated = await agent.digest.write(entry.channel, entry.chat_id)
        return DeletedMemory(deleted or entry, deleted is None, updated)

    async def _locate(self, memory_id: str) -> tuple[IMemoryRepository, MemoryEntry] | None:
        for repo in {id(a.repo): a.repo for a in self._agents}.values():
            entry = await repo.get_by_id(memory_id)
            if entry is not None:
                return repo, entry
        return None


def _scope(user: str | None) -> tuple[str | None, str | None]:
    return (USER_CHANNEL, user) if user is not None else (None, None)


def utc(moment: datetime) -> datetime:
    """Los recuerdos viejos se guardaron sin zona, en UTC."""
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
