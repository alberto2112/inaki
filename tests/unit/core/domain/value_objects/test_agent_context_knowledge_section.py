"""
Tests unitarios para la sección "## Relevant Knowledge" de AgentContext.

Verifica:
- La sección se renderiza cuando knowledge_chunks no está vacía
- La sección está ausente cuando knowledge_chunks está vacía (default)
- Los fragmentos se agrupan correctamente por source_id
- El header es en inglés ("## Relevant Knowledge")
"""

from __future__ import annotations

from inaki.kernel.domain.agent_context import AgentContext
from inaki.kernel.domain.knowledge_chunk import KnowledgeChunk


def _make_chunk(
    source_id: str = "memory",
    content: str = "fragmento de prueba",
    score: float = 0.8,
) -> KnowledgeChunk:
    return KnowledgeChunk(source_id=source_id, content=content, score=score)


class TestKnowledgeSectionAbsent:
    """La sección no aparece cuando no hay chunks."""

    def test_without_chunks_no_section_appears(self) -> None:
        ctx = AgentContext(agent_id="agente-1")
        prompt = ctx.build_system_prompt(base_prompt="Sistema base")

        assert "## Relevant Knowledge" not in prompt

    def test_knowledge_chunks_empty_by_default(self) -> None:
        ctx = AgentContext(agent_id="agente-1")
        assert ctx.knowledge_chunks == []

    def test_explicit_empty_list_does_not_render(self) -> None:
        ctx = AgentContext(agent_id="agente-1", knowledge_chunks=[])
        prompt = ctx.build_system_prompt(base_prompt="Sistema")

        assert "## Relevant Knowledge" not in prompt


class TestKnowledgeSectionPresent:
    """La sección se renderiza con el formato correcto cuando hay chunks."""

    def test_one_chunk_renders_section(self) -> None:
        ctx = AgentContext(
            agent_id="agente-1",
            knowledge_chunks=[_make_chunk(content="Inaki es un asistente")],
        )
        prompt = ctx.build_system_prompt(base_prompt="Sistema")

        assert "## Relevant Knowledge" in prompt
        assert "Inaki es un asistente" in prompt

    def test_header_in_english(self) -> None:
        """El header debe ser exactamente '## Relevant Knowledge' (inglés)."""
        ctx = AgentContext(
            agent_id="agente-1",
            knowledge_chunks=[_make_chunk()],
        )
        prompt = ctx.build_system_prompt(base_prompt="Sistema")

        assert "## Relevant Knowledge" in prompt
        # No debe aparecer versión en español
        assert "## Conocimiento Relevante" not in prompt

    def test_score_formatted_in_section(self) -> None:
        ctx = AgentContext(
            agent_id="agente-1",
            knowledge_chunks=[_make_chunk(score=0.75)],
        )
        prompt = ctx.build_system_prompt(base_prompt="Sistema")

        # Score debe aparecer con 2 decimales según formato [score]
        assert "[0.75]" in prompt

    def test_chunk_content_appears(self) -> None:
        ctx = AgentContext(
            agent_id="agente-1",
            knowledge_chunks=[_make_chunk(content="Mi contenido especial")],
        )
        prompt = ctx.build_system_prompt(base_prompt="Sistema")

        assert "Mi contenido especial" in prompt


class TestKnowledgeSectionGroupedBySourceId:
    """Los fragmentos se agrupan por source_id con sub-headers."""

    def test_one_source_id_generates_sub_header(self) -> None:
        ctx = AgentContext(
            agent_id="agente-1",
            knowledge_chunks=[
                _make_chunk(source_id="memory", content="mem 1"),
                _make_chunk(source_id="memory", content="mem 2"),
            ],
        )
        prompt = ctx.build_system_prompt(base_prompt="Sistema")

        assert "### memory" in prompt
        assert "mem 1" in prompt
        assert "mem 2" in prompt

    def test_multiple_sources_generate_separate_sub_headers(self) -> None:
        ctx = AgentContext(
            agent_id="agente-1",
            knowledge_chunks=[
                _make_chunk(source_id="memory", content="recuerdo"),
                _make_chunk(source_id="docs-proyecto", content="documentación"),
            ],
        )
        prompt = ctx.build_system_prompt(base_prompt="Sistema")

        assert "### memory" in prompt
        assert "### docs-proyecto" in prompt
        assert "recuerdo" in prompt
        assert "documentación" in prompt

    def test_group_order_follows_order_of_appearance(self) -> None:
        """El grupo que aparece primero en knowledge_chunks sale primero."""
        ctx = AgentContext(
            agent_id="agente-1",
            knowledge_chunks=[
                _make_chunk(source_id="docs", content="primero"),
                _make_chunk(source_id="memory", content="segundo"),
            ],
        )
        prompt = ctx.build_system_prompt(base_prompt="Sistema")

        pos_docs = prompt.index("### docs")
        pos_memory = prompt.index("### memory")
        assert pos_docs < pos_memory

    def test_chunks_of_same_source_grouped_together(self) -> None:
        """Tres chunks de 'memory' deben quedar bajo el mismo ### memory."""
        ctx = AgentContext(
            agent_id="agente-1",
            knowledge_chunks=[
                _make_chunk(source_id="memory", content="A"),
                _make_chunk(source_id="memory", content="B"),
                _make_chunk(source_id="memory", content="C"),
            ],
        )
        prompt = ctx.build_system_prompt(base_prompt="Sistema")

        # Solo debe haber una ocurrencia de "### memory"
        assert prompt.count("### memory") == 1
        # Los tres contenidos deben aparecer
        assert "A" in prompt
        assert "B" in prompt
        assert "C" in prompt


class TestKnowledgeSectionPosition:
    """La sección aparece en el lugar correcto del prompt (antes de extra_sections)."""

    def test_knowledge_section_appears_before_extra_sections(self) -> None:
        ctx = AgentContext(
            agent_id="agente-1",
            knowledge_chunks=[_make_chunk(content="knowledge content")],
        )
        prompt = ctx.build_system_prompt(
            base_prompt="Sistema",
            extra_sections=["Extra sección final"],
        )

        pos_knowledge = prompt.index("## Relevant Knowledge")
        pos_extra = prompt.index("Extra sección final")
        assert pos_knowledge < pos_extra

    def test_knowledge_section_appears_after_skills(self) -> None:
        from inaki.kernel.domain.skill import Skill

        ctx = AgentContext(
            agent_id="agente-1",
            skills=[Skill(id="s1", name="Skill1", description="desc skill")],
            knowledge_chunks=[_make_chunk(content="knowledge content")],
        )
        prompt = ctx.build_system_prompt(base_prompt="Sistema")

        pos_skills = prompt.index("## Skills disponibles:")
        pos_knowledge = prompt.index("## Relevant Knowledge")
        assert pos_skills < pos_knowledge
