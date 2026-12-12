"""
KnowledgeOrchestrator — fan-out a N fuentes de conocimiento en paralelo.

Características:
  - Consulta todas las fuentes en paralelo via asyncio.gather.
  - Aísla fallos por fuente: si una fuente falla, las demás siguen.
  - Aplica un cap total (max_total_chunks) después de ordenar por score desc.
  - No tiene dependencias fuera del kernel y ``shared``.
"""

from __future__ import annotations

import asyncio
import logging

from inaki.kernel.domain.knowledge_chunk import KnowledgeChunk
from inaki.kernel.ports.knowledge_port import IKnowledgeSource

logger = logging.getLogger(__name__)


class KnowledgeOrchestrator:
    """Orquesta la recuperación paralela de fragmentos desde múltiples fuentes."""

    def __init__(
        self,
        sources: list[IKnowledgeSource],
        max_total_chunks: int = 10,
        pre_fetch_enabled: bool = True,
        default_top_k_per_source: int = 3,
        default_min_score: float = 0.5,
    ) -> None:
        self._sources = sources
        self._cap = max_total_chunks
        # Parámetros almacenados aquí para que RunAgentUseCase los lea sin necesitar
        # GlobalConfig (mantiene el kernel desacoplado de la config).
        self._pre_fetch_enabled = pre_fetch_enabled
        self._default_top_k_per_source = default_top_k_per_source
        self._default_min_score = default_min_score

    @property
    def source_ids(self) -> list[str]:
        """IDs de las fuentes registradas, en orden de registro."""
        return [source.source_id for source in self._sources]

    @property
    def pre_fetch_enabled(self) -> bool:
        """Si False, el pre-fetch automático por turno se saltea."""
        return self._pre_fetch_enabled

    @property
    def default_top_k_per_source(self) -> int:
        """top_k por fuente usado en el pre-fetch por turno."""
        return self._default_top_k_per_source

    @property
    def default_min_score(self) -> float:
        """min_score usado en el pre-fetch por turno."""
        return self._default_min_score

    async def retrieve_all(
        self,
        query_vec: list[float],
        top_k: int,
        min_score: float,
    ) -> list[KnowledgeChunk]:
        """
        Consulta todas las fuentes en paralelo y devuelve los mejores fragmentos.

        El resultado está ordenado por score descendente y limitado a
        max_total_chunks fragmentos en total.

        Las fuentes que fallan emiten un WARNING en structlog y se ignoran
        (fail-isolation); el resto de fuentes sigue procesándose normalmente.

        Args:
            query_vec: Vector de embedding de la consulta.
            top_k: Fragmentos máximos por fuente.
            min_score: Score mínimo de similitud coseno.

        Returns:
            Lista de KnowledgeChunk ordenada por score desc, con cap aplicado.
        """

        async def _query_source(source: IKnowledgeSource) -> list[KnowledgeChunk]:
            try:
                return await source.search(query_vec, top_k, min_score)
            except Exception as exc:
                logger.warning(
                    "KnowledgeSource '%s' falló durante la consulta: %s",
                    source.source_id,
                    exc,
                )
                return []

        results = await asyncio.gather(*(_query_source(source) for source in self._sources))

        # Aplanar, ordenar por score desc, aplicar cap
        fragments: list[KnowledgeChunk] = [chunk for group in results for chunk in group]
        fragments.sort(key=lambda c: c.score, reverse=True)
        return fragments[: self._cap]
