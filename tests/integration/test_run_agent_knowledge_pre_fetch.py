"""
Test de integración: pre-fetch de knowledge popula AgentContext.knowledge_chunks.

Usa SQLite real (en memoria) para MemoryRepository y KnowledgeOrchestrator.
El LLM y el embedder son mocks controlados.
"""

from __future__ import annotations

import math
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from inaki.kernel.domain.memory import MemoryEntry
from inaki.kernel.domain.llm_response import LLMResponse
from inaki.kernel.run_agent import RunAgentUseCase
from inaki.knowledge.adapters.sqlite_memory_knowledge_source import (
    SqliteMemoryKnowledgeSource,
)
from inaki.knowledge.orchestrator import KnowledgeOrchestrator
from inaki.memory.adapters.sqlite_memory_repo import SQLiteMemoryRepository
from inaki.app.settings import build_run_agent_settings


def _normalized_vec(n: int = 384, value: float = 1.0) -> list[float]:
    """Vector unitario simple de dimensión n."""
    norm = math.sqrt(n * value**2)
    return [value / norm] * n


@pytest.fixture
def db_memory(tmp_path: Path) -> SQLiteMemoryRepository:
    """Repositorio de memoria real con SQLite en disco temporal."""
    mock_embedder = MagicMock()
    mock_embedder.embed_query = AsyncMock(return_value=_normalized_vec())
    return SQLiteMemoryRepository(str(tmp_path / "mem.db"), mock_embedder)


@pytest.fixture
def unit_mock_embedder() -> MagicMock:
    """Embedder que devuelve un vector unitario fijo."""
    embedder = MagicMock()
    embedder.embed_query = AsyncMock(return_value=_normalized_vec())
    return embedder


@pytest.fixture
def knowledge_orchestrator(db_memory: SQLiteMemoryRepository) -> KnowledgeOrchestrator:
    source = SqliteMemoryKnowledgeSource(
        memory=db_memory, agent_id="test", get_identity=lambda: None
    )
    return KnowledgeOrchestrator(sources=[source], max_total_chunks=10)


@pytest.fixture
def use_case(
    agent_config,
    mock_llm,
    db_memory: SQLiteMemoryRepository,
    unit_mock_embedder,
    mock_skills,
    mock_history,
    mock_tools,
    knowledge_orchestrator: KnowledgeOrchestrator,
) -> RunAgentUseCase:
    return RunAgentUseCase(
        llm=mock_llm,
        memory=db_memory,
        embedder=unit_mock_embedder,
        skills=mock_skills,
        history=mock_history,
        tools=mock_tools,
        settings=build_run_agent_settings(agent_config),
        knowledge_orchestrator=knowledge_orchestrator,
    )


class TestPreFetchPopulatesKnowledgeChunks:
    """El pre-fetch de knowledge popula AgentContext.knowledge_chunks."""

    async def test_pre_fetch_with_empty_memory_does_not_fail(
        self,
        use_case: RunAgentUseCase,
        mock_llm,
    ) -> None:
        """Con memoria vacía el use case ejecuta sin error."""
        mock_llm.complete.return_value = LLMResponse.of_text("Respuesta sin contexto")

        response = await use_case.execute("¿Qué recuerdas de mí?")
        assert response == "Respuesta sin contexto"

    async def test_pre_fetch_with_stored_memories(
        self,
        db_memory: SQLiteMemoryRepository,
        use_case: RunAgentUseCase,
        mock_llm,
    ) -> None:
        """Memorias almacenadas en SQLite real son recuperadas y pasan al sistema."""
        # Almacenar una memoria relevante en la DB real
        entry = MemoryEntry(
            content="El usuario se llama Martín y vive en Buenos Aires.",
            embedding=_normalized_vec(),
            relevance=0.9,
            tags=["perfil"],
            agent_id="test",
        )
        await db_memory.store(entry)

        mock_llm.complete.return_value = LLMResponse.of_text("Hola Martín")

        # El pre-fetch ocurre en execute(); capturamos el system_prompt que llega al LLM
        captured_system_prompt: list[str] = []

        async def _capture_complete(messages, system_prompt, tools=None):
            captured_system_prompt.append(system_prompt or "")
            return LLMResponse.of_text("Hola Martín")

        mock_llm.complete = _capture_complete

        await use_case.execute("¿Cómo me llamo?")

        # El system prompt debe contener la sección de knowledge
        assert len(captured_system_prompt) >= 1
        system_prompt = captured_system_prompt[0]

        assert "## Relevant Knowledge" in system_prompt
        assert "Martín" in system_prompt

    async def test_pre_fetch_score_in_valid_range(
        self,
        db_memory: SQLiteMemoryRepository,
        knowledge_orchestrator: KnowledgeOrchestrator,
        unit_mock_embedder,
    ) -> None:
        """Los scores del pre-fetch deben estar en [-1, 1]."""
        entry = MemoryEntry(
            content="Contenido de prueba",
            embedding=_normalized_vec(),
            relevance=0.5,
            tags=[],
            agent_id="test",
        )
        await db_memory.store(entry)

        query_vec = _normalized_vec()
        chunks = await knowledge_orchestrator.retrieve_all(
            query_vec=query_vec,
            top_k=5,
            min_score=0.0,
        )

        assert len(chunks) >= 1
        for chunk in chunks:
            assert -1.0 <= chunk.score <= 1.0

    async def test_without_orchestrator_execute_works_normally(
        self,
        agent_config,
        mock_llm,
        mock_memory,
        unit_mock_embedder,
        mock_skills,
        mock_history,
        mock_tools,
    ) -> None:
        """Con knowledge_orchestrator=None el use case funciona sin error."""
        use_case_without_knowledge = RunAgentUseCase(
            llm=mock_llm,
            memory=mock_memory,
            embedder=unit_mock_embedder,
            skills=mock_skills,
            history=mock_history,
            tools=mock_tools,
            settings=build_run_agent_settings(agent_config),
            knowledge_orchestrator=None,
        )
        mock_llm.complete.return_value = LLMResponse.of_text("OK sin knowledge")

        response = await use_case_without_knowledge.execute("hola")
        assert response == "OK sin knowledge"


class TestPreFetchBypassOnShortInput:
    """El pre-fetch se saltea con short-input bypass."""

    async def test_active_bypass_does_not_call_orchestrator(
        self,
        mock_llm,
        db_memory,
        unit_mock_embedder,
        mock_skills,
        mock_history,
        mock_tools,
    ) -> None:
        from inaki.kernel.domain.conversation_state import ConversationState
        from inaki.config import (
            AgentConfig,
            ChatHistoryConfig,
            EmbeddingConfig,
            LLMConfig,
            MemoriesConfig,
            SemanticRoutingConfig,
        )

        # Config con min_words_threshold=5 → input "ok" (1 palabra) activa bypass
        agent_config_bypass = AgentConfig(
            id="test-bypass",
            name="Test Bypass",
            description="Agente de test con bypass",
            system_prompt="Sistema",
            llm=LLMConfig(provider="openrouter", model="test-model"),
            embedding=EmbeddingConfig(provider="e5_onnx", model_dirname="models/test"),
            memories=MemoriesConfig(db_filename=":memory:"),
            chat_history=ChatHistoryConfig(db_filename="/tmp/inaki_test/history_bypass.db"),
            semantic_routing=SemanticRoutingConfig(min_words_threshold=5),
        )

        # Configurar sticky state con selecciones previas para activar bypass
        mock_history.load_state.return_value = ConversationState(
            sticky_skills={"skill-1": 999},
            sticky_tools={"knowledge_search": 999},
        )

        orchestrator_mock = MagicMock()
        orchestrator_mock.retrieve_all = AsyncMock(return_value=[])
        orchestrator_mock.source_ids = []

        use_case_bypass = RunAgentUseCase(
            llm=mock_llm,
            memory=db_memory,
            embedder=unit_mock_embedder,
            skills=mock_skills,
            history=mock_history,
            tools=mock_tools,
            settings=build_run_agent_settings(agent_config_bypass),
            knowledge_orchestrator=orchestrator_mock,
        )

        mock_llm.complete.return_value = LLMResponse.of_text("ok")
        # Input corto "ok" (1 palabra < 5 threshold) con sticky previo → bypass activo
        await use_case_bypass.execute("ok")

        # El orquestador NO debe ser llamado en bypass
        orchestrator_mock.retrieve_all.assert_not_called()
