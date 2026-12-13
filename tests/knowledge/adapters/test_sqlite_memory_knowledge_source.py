"""
Tests unitarios para SqliteMemoryKnowledgeSource.

Verifica:
- La fórmula score = 1 - d² / 2 se aplica correctamente
- El filtro min_score descarta fragmentos por debajo del umbral
- include_memory: false en el container produce lista vacía
"""

from __future__ import annotations

import math
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from inaki.kernel.domain.memory import MemoryEntry
from inaki.knowledge.adapters.sqlite_memory_knowledge_source import (
    SqliteMemoryKnowledgeSource,
)


def _make_entry(id: str = "mem-1", content: str = "contenido de prueba") -> MemoryEntry:
    return MemoryEntry(
        id=id,
        content=content,
        embedding=[],
        relevance=0.9,
        tags=["test"],
        created_at=datetime(2024, 1, 1),
        agent_id="agente-prueba",
    )


class TestScoringFormula:
    """Verifica que score = 1 - d² / 2 se aplica correctamente."""

    async def test_score_for_zero_distance(self) -> None:
        """Distancia 0 → coseno 1 (vectores idénticos)."""
        memory = MagicMock()
        entry = _make_entry()
        memory.search_with_scores = AsyncMock(return_value=[(entry, 1.0)])

        source = SqliteMemoryKnowledgeSource(
            memory=memory, agent_id="agente-prueba", get_identity=lambda: None
        )
        # min_score=0 para no filtrar nada
        result = await source.search(query_vec=[0.1] * 384, top_k=5, min_score=0.0)

        assert len(result) == 1
        assert result[0].score == pytest.approx(1.0)

    async def test_score_for_distance_sqrt2(self) -> None:
        """Distancia √2 → coseno 0 (vectores ortogonales)."""
        memory = MagicMock()
        entry = _make_entry()
        l2_distance = math.sqrt(2)
        expected_score = 1.0 - (l2_distance**2) / 2.0  # = 0.0
        memory.search_with_scores = AsyncMock(return_value=[(entry, expected_score)])

        source = SqliteMemoryKnowledgeSource(
            memory=memory, agent_id="agente-prueba", get_identity=lambda: None
        )
        result = await source.search(query_vec=[0.1] * 384, top_k=5, min_score=0.0)

        assert len(result) == 1
        assert result[0].score == pytest.approx(0.0, abs=1e-6)

    async def test_score_for_distance_two(self) -> None:
        """Distancia 2 → coseno -1 (vectores opuestos)."""
        memory = MagicMock()
        entry = _make_entry()
        expected_score = 1.0 - (2.0**2) / 2.0  # = -1.0
        memory.search_with_scores = AsyncMock(return_value=[(entry, expected_score)])

        source = SqliteMemoryKnowledgeSource(
            memory=memory, agent_id="agente-prueba", get_identity=lambda: None
        )
        result = await source.search(query_vec=[0.1] * 384, top_k=5, min_score=-1.0)

        assert len(result) == 1
        assert result[0].score == pytest.approx(-1.0)

    async def test_partial_positive_score(self) -> None:
        """Distancia 1 → coseno 0.5."""
        memory = MagicMock()
        entry = _make_entry()
        expected_score = 1.0 - (1.0**2) / 2.0  # = 0.5
        memory.search_with_scores = AsyncMock(return_value=[(entry, expected_score)])

        source = SqliteMemoryKnowledgeSource(
            memory=memory, agent_id="agente-prueba", get_identity=lambda: None
        )
        result = await source.search(query_vec=[0.1] * 384, top_k=5, min_score=0.0)

        assert len(result) == 1
        assert result[0].score == pytest.approx(0.5)


class TestMinScoreFiltering:
    """Verifica que min_score descarta fragmentos poco relevantes."""

    async def test_filters_by_min_score(self) -> None:
        """Fragmentos con score efectivo < min_score se descartan."""
        memory = MagicMock()
        high_entry = _make_entry(id="mem-alta", content="relevante")
        low_entry = _make_entry(id="mem-baja", content="irrelevante")
        memory.search_with_scores = AsyncMock(
            return_value=[
                (high_entry, 0.8),
                (low_entry, 0.2),
            ]
        )

        source = SqliteMemoryKnowledgeSource(
            memory=memory, agent_id="agente-prueba", get_identity=lambda: None
        )
        result = await source.search(query_vec=[0.1] * 384, top_k=5, min_score=0.5)

        assert len(result) == 1
        assert result[0].content == "relevante"
        assert result[0].score == pytest.approx(0.8)

    async def test_negative_score_treated_as_zero_for_min_score(self) -> None:
        """Score negativo → max(0, score)=0 → descartado cuando min_score > 0."""
        memory = MagicMock()
        entry = _make_entry()
        memory.search_with_scores = AsyncMock(return_value=[(entry, -0.3)])

        source = SqliteMemoryKnowledgeSource(
            memory=memory, agent_id="agente-prueba", get_identity=lambda: None
        )
        # min_score=0.1: score efectivo = max(0, -0.3) = 0.0 < 0.1 → descartado
        result = await source.search(query_vec=[0.1] * 384, top_k=5, min_score=0.1)

        assert result == []

    async def test_min_score_zero_includes_negative_scores(self) -> None:
        """Con min_score=0.0: max(0, score_neg)=0 ≥ 0.0 → se incluye."""
        memory = MagicMock()
        entry = _make_entry()
        memory.search_with_scores = AsyncMock(return_value=[(entry, -0.1)])

        source = SqliteMemoryKnowledgeSource(
            memory=memory, agent_id="agente-prueba", get_identity=lambda: None
        )
        result = await source.search(query_vec=[0.1] * 384, top_k=5, min_score=0.0)

        assert len(result) == 1
        assert result[0].score == pytest.approx(-0.1)

    async def test_all_filtered_returns_empty_list(self) -> None:
        """Todos los resultados por debajo del umbral → lista vacía."""
        memory = MagicMock()
        entries = [(_make_entry(id=f"mem-{i}"), 0.1) for i in range(3)]
        memory.search_with_scores = AsyncMock(return_value=entries)

        source = SqliteMemoryKnowledgeSource(
            memory=memory, agent_id="agente-prueba", get_identity=lambda: None
        )
        result = await source.search(query_vec=[0.1] * 384, top_k=5, min_score=0.9)

        assert result == []

    async def test_without_results_in_repo(self) -> None:
        """Repositorio vacío → lista vacía."""
        memory = MagicMock()
        memory.search_with_scores = AsyncMock(return_value=[])

        source = SqliteMemoryKnowledgeSource(
            memory=memory, agent_id="agente-prueba", get_identity=lambda: None
        )
        result = await source.search(query_vec=[0.1] * 384, top_k=5, min_score=0.0)

        assert result == []


class TestKnowledgeChunkShape:
    """Verifica que los KnowledgeChunk producidos tienen la forma esperada."""

    async def test_source_id_is_memory(self) -> None:
        memory = MagicMock()
        entry = _make_entry(content="test chunk")
        memory.search_with_scores = AsyncMock(return_value=[(entry, 0.75)])

        source = SqliteMemoryKnowledgeSource(
            memory=memory, agent_id="agente-prueba", get_identity=lambda: None
        )
        result = await source.search(query_vec=[0.1] * 384, top_k=5, min_score=0.0)

        assert result[0].source_id == "memory"

    async def test_metadata_contains_memory_fields(self) -> None:
        memory = MagicMock()
        entry = _make_entry(id="mem-abc", content="test")
        memory.search_with_scores = AsyncMock(return_value=[(entry, 0.6)])

        source = SqliteMemoryKnowledgeSource(
            memory=memory, agent_id="agente-prueba", get_identity=lambda: None
        )
        result = await source.search(query_vec=[0.1] * 384, top_k=5, min_score=0.0)

        meta = result[0].metadata
        assert meta["id"] == "mem-abc"
        assert "relevance" in meta
        assert "tags" in meta
        assert "created_at" in meta


class TestIncludeMemoryFalse:
    """
    Simula el comportamiento de include_memory: false.

    El container NO registra SqliteMemoryKnowledgeSource cuando include_memory es False.
    Aquí verificamos que con una lista vacía de fuentes el orquestador no devuelve chunks.
    """

    async def test_without_sources_returns_empty_list(self) -> None:
        from inaki.knowledge.orchestrator import KnowledgeOrchestrator

        orchestrator = KnowledgeOrchestrator(sources=[], max_total_chunks=10)
        result = await orchestrator.retrieve_all(
            query_vec=[0.1] * 384,
            top_k=5,
            min_score=0.0,
        )
        assert result == []


class TestScope:
    """The RAG source reads the agent's memories of the turn's scope only."""

    async def test_searches_the_agent_and_the_turn_scope(self) -> None:
        from inaki.shared.identity import IdentityScope

        memory = MagicMock()
        memory.search_with_scores = AsyncMock(return_value=[])
        source = SqliteMemoryKnowledgeSource(
            memory=memory,
            agent_id="inaki",
            get_identity=lambda: IdentityScope("telegram", "-100"),
        )

        await source.search([0.1] * 384, top_k=3, min_score=0.0)

        memory.search_with_scores.assert_awaited_once_with(
            [0.1] * 384, top_k=3, agent_id="inaki", channel="telegram", chat_id="-100"
        )

    async def test_without_identity_searches_the_whole_agent(self) -> None:
        memory = MagicMock()
        memory.search_with_scores = AsyncMock(return_value=[])
        source = SqliteMemoryKnowledgeSource(
            memory=memory, agent_id="inaki", get_identity=lambda: None
        )

        await source.search([0.1] * 384, top_k=3, min_score=0.0)

        memory.search_with_scores.assert_awaited_once_with(
            [0.1] * 384, top_k=3, agent_id="inaki", channel=None, chat_id=None
        )
