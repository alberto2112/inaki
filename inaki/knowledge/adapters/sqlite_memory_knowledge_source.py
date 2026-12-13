"""
SqliteMemoryKnowledgeSource — adapta IMemoryRepository como fuente de conocimiento.

Wraps search_with_scores() de IMemoryRepository y expone IKnowledgeSource.
Aplica un umbral mínimo de score (min_score) para descartar resultados poco relevantes.

Lee SOLO los recuerdos del agente en el scope del turno (la persona o el grupo de
la conversación, el mismo ``get_identity()`` que la tool ``memory``): lo que entra
en el prompt de un grupo o de un invitado nunca son los recuerdos de otra persona.
Sin identidad ni contexto (scheduler, ``[bg-N]``) lee todo el agente.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from inaki.kernel.domain.knowledge_chunk import KnowledgeChunk
from inaki.kernel.ports.knowledge_port import IKnowledgeSource
from inaki.kernel.ports.memory_port import IMemoryRepository
from inaki.shared.identity import IdentityScope

logger = logging.getLogger(__name__)


class SqliteMemoryKnowledgeSource(IKnowledgeSource):
    """Fuente de conocimiento que consulta la memoria SQLite del agente."""

    def __init__(
        self,
        memory: IMemoryRepository,
        *,
        agent_id: str,
        get_identity: Callable[[], IdentityScope | None],
    ) -> None:
        self._memory = memory
        self._agent_id = agent_id
        self._get_identity = get_identity

    @property
    def source_id(self) -> str:
        return "memory"

    @property
    def description(self) -> str:
        return "Memorias a largo plazo del agente (SQLite + sqlite-vec)"

    async def search(
        self,
        query_vec: list[float],
        top_k: int,
        min_score: float,
    ) -> list[KnowledgeChunk]:
        """
        Busca en la memoria del agente y devuelve KnowledgeChunks con score ≥ min_score.

        Args:
            query_vec: Vector de embedding de la consulta.
            top_k: Número máximo de resultados a solicitar al repositorio.
            min_score: Umbral mínimo de score coseno. Los resultados por debajo
                de este umbral se descartan (se aplica max(0, score) antes de comparar).

        Returns:
            Lista de KnowledgeChunk filtrada por min_score, ordenada por score desc.
        """
        identity = self._get_identity()
        pairs = await self._memory.search_with_scores(
            query_vec,
            top_k=top_k,
            agent_id=self._agent_id,
            channel=identity.channel if identity is not None else None,
            chat_id=identity.chat_id if identity is not None else None,
        )

        fragments: list[KnowledgeChunk] = []
        for entry, score in pairs:
            # Clamp negatives a 0 para la comparación con min_score
            effective_score = max(0.0, score)
            if effective_score < min_score:
                logger.debug(
                    "SqliteMemoryKnowledgeSource: descartando fragmento (score=%.4f < min_score=%.4f) id=%s",
                    score,
                    min_score,
                    entry.id,
                )
                continue

            fragments.append(
                KnowledgeChunk(
                    source_id=self.source_id,
                    content=entry.content,
                    score=score,
                    metadata={
                        "id": entry.id,
                        "relevance": entry.relevance,
                        "tags": entry.tags,
                        "created_at": entry.created_at.isoformat(),
                    },
                )
            )

        return fragments
