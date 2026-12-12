"""
Tests unitarios para KnowledgeSearchTool.

Verifica:
- Búsqueda básica retorna ToolResult con éxito
- Filtro por source (parámetro 'source')
- Source desconocido retorna ToolResult con error (sin excepción)
- Query vacía retorna error sin llamar al orquestador
- top_k se pasa correctamente
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from inaki.kernel.domain.knowledge_chunk import KnowledgeChunk
from inaki.knowledge.tools.knowledge_search_tool import KnowledgeSearchTool


def _make_chunk(
    source_id: str = "memory",
    content: str = "fragmento de prueba",
    score: float = 0.8,
) -> KnowledgeChunk:
    return KnowledgeChunk(source_id=source_id, content=content, score=score)


def _make_tool(chunks: list[KnowledgeChunk] | None = None, source_ids: list[str] | None = None):
    """Crea KnowledgeSearchTool con mocks del orquestador y embedder."""
    orchestrator = MagicMock()
    orchestrator.source_ids = list(source_ids or ["memory"])
    orchestrator.retrieve_all = AsyncMock(return_value=chunks or [])

    embedder = MagicMock()
    embedder.embed_query = AsyncMock(return_value=[0.1] * 384)

    return KnowledgeSearchTool(orchestrator=orchestrator, embedder=embedder), orchestrator, embedder


class TestBasicQuery:
    """Búsqueda básica sin filtros."""

    async def test_basic_query_returns_success(self) -> None:
        chunks = [_make_chunk(content="Inaki es un asistente")]
        tool, orchestrator, _ = _make_tool(chunks=chunks)

        result = await tool.execute(query="asistente")

        assert result.success is True
        assert "Inaki es un asistente" in result.output
        orchestrator.retrieve_all.assert_called_once()

    async def test_without_results_returns_success_with_message(self) -> None:
        tool, _, _ = _make_tool(chunks=[])

        result = await tool.execute(query="algo inexistente")

        assert result.success is True
        assert "No relevant results" in result.output

    async def test_empty_query_returns_error_without_calling_orchestrator(self) -> None:
        tool, orchestrator, _ = _make_tool()

        result = await tool.execute(query="")

        assert result.success is False
        assert result.error == "query empty"
        orchestrator.retrieve_all.assert_not_called()

    async def test_whitespace_only_query_returns_error(self) -> None:
        tool, orchestrator, _ = _make_tool()

        result = await tool.execute(query="   ")

        assert result.success is False
        orchestrator.retrieve_all.assert_not_called()

    async def test_output_includes_source_id_and_score(self) -> None:
        chunks = [_make_chunk(source_id="memory", content="test", score=0.75)]
        tool, _, _ = _make_tool(chunks=chunks)

        result = await tool.execute(query="test")

        assert "memory" in result.output
        assert "0.750" in result.output

    async def test_tool_name_is_knowledge_search(self) -> None:
        tool, _, _ = _make_tool()
        assert tool.name == "knowledge_search"


class TestSourceFilter:
    """Filtro por source_id."""

    async def test_known_source_filters_correctly(self) -> None:
        chunks = [
            _make_chunk(source_id="memory", content="memoria"),
            _make_chunk(source_id="docs", content="doc"),
        ]
        tool, _, _ = _make_tool(chunks=chunks, source_ids=["memory", "docs"])

        result = await tool.execute(query="test", source="memory")

        assert result.success is True
        assert "memoria" in result.output
        assert "doc" not in result.output

    async def test_unknown_source_returns_error_without_exception(self) -> None:
        """Source ID inexistente debe retornar ToolResult con error, nunca lanzar excepción."""
        tool, _, _ = _make_tool(source_ids=["memory"])

        result = await tool.execute(query="test", source="fuente-inexistente")

        assert result.success is False
        assert result.error is not None
        assert "unknown source" in result.error
        assert "fuente-inexistente" in result.output

    async def test_unknown_source_lists_available_sources(self) -> None:
        tool, _, _ = _make_tool(source_ids=["memory", "docs-proyecto"])

        result = await tool.execute(query="test", source="inexistente")

        # Debe listar las fuentes disponibles en el mensaje de error
        assert "memory" in result.output or "docs-proyecto" in result.output

    async def test_without_source_queries_all_sources(self) -> None:
        chunks = [
            _make_chunk(source_id="memory", content="memoria"),
            _make_chunk(source_id="docs", content="doc"),
        ]
        tool, orchestrator, _ = _make_tool(chunks=chunks, source_ids=["memory", "docs"])

        result = await tool.execute(query="test")

        # Sin filtro → todos los chunks
        assert "memoria" in result.output
        assert "doc" in result.output


class TestTopK:
    """El parámetro top_k se pasa al orquestador correctamente."""

    async def test_top_k_default_is_five(self) -> None:
        tool, orchestrator, _ = _make_tool()

        await tool.execute(query="test")

        call_kwargs = orchestrator.retrieve_all.call_args
        assert call_kwargs.kwargs["top_k"] == 5

    async def test_custom_top_k(self) -> None:
        tool, orchestrator, _ = _make_tool()

        await tool.execute(query="test", top_k=3)

        call_kwargs = orchestrator.retrieve_all.call_args
        assert call_kwargs.kwargs["top_k"] == 3

    async def test_top_k_is_clamped_to_maximum_twenty(self) -> None:
        tool, orchestrator, _ = _make_tool()

        await tool.execute(query="test", top_k=999)

        call_kwargs = orchestrator.retrieve_all.call_args
        assert call_kwargs.kwargs["top_k"] == 20

    async def test_top_k_is_clamped_to_minimum_one(self) -> None:
        tool, orchestrator, _ = _make_tool()

        await tool.execute(query="test", top_k=0)

        call_kwargs = orchestrator.retrieve_all.call_args
        assert call_kwargs.kwargs["top_k"] == 1


class TestErrorHandling:
    """Errores del orquestador o embedder se convierten en ToolResult con error."""

    async def test_embedder_exception_returns_error(self) -> None:
        tool, orchestrator, embedder = _make_tool()
        embedder.embed_query = AsyncMock(side_effect=RuntimeError("embedder caído"))

        result = await tool.execute(query="test")

        assert result.success is False
        assert result.retryable is True
        assert "Error searching" in result.output

    async def test_orchestrator_exception_returns_error(self) -> None:
        tool, orchestrator, _ = _make_tool()
        orchestrator.retrieve_all = AsyncMock(side_effect=Exception("fallo de DB"))

        result = await tool.execute(query="test")

        assert result.success is False
        assert result.retryable is True
