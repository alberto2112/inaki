"""``inaki.knowledge.wiring``: fuentes en orden, una lista viva, tools armadas."""

from __future__ import annotations

from unittest.mock import MagicMock

from inaki.config import AgentConfig, GlobalConfig
from inaki.knowledge.adapters.sqlite_memory_knowledge_source import SqliteMemoryKnowledgeSource
from inaki.knowledge.tools.knowledge_admin_tool import KnowledgeAdminTool
from inaki.knowledge.tools.knowledge_search_tool import KnowledgeSearchTool
from inaki.knowledge.wiring import build_knowledge, build_knowledge_tools

_AGENT = {
    "id": "dev",
    "name": "Dev",
    "description": "agente de prueba",
    "llm": {},
    "embedding": {},
    "memories": {"db_filename": ":memory:"},
    "chat_history": {},
}


def _global(**knowledge: object) -> GlobalConfig:
    base: dict[str, object] = {
        "app": {},
        "llm": {},
        "embedding": {},
        "chat_history": {},
        "memories": {"db_filename": ":memory:"},
    }
    if knowledge:
        base["knowledge"] = knowledge
    return GlobalConfig.model_validate(base)


def _agent() -> AgentConfig:
    return AgentConfig.model_validate(_AGENT)


def test_memory_is_first_source_and_parameters_come_from_config() -> None:
    bundle = build_knowledge(
        _global(max_total_chunks=7, top_k_per_source=2, min_score=0.9),
        _agent(),
        memory=MagicMock(),
        embedder=MagicMock(),
        get_identity=lambda: None,
    )

    assert isinstance(bundle.sources[0], SqliteMemoryKnowledgeSource)
    assert bundle.orchestrator._cap == 7
    assert bundle.orchestrator._default_top_k_per_source == 2
    assert bundle.orchestrator._default_min_score == 0.9


def test_without_include_memory_there_is_no_memory_source() -> None:
    bundle = build_knowledge(
        _global(include_memory=False),
        _agent(),
        memory=MagicMock(),
        embedder=MagicMock(),
        get_identity=lambda: None,
    )

    assert bundle.sources == []


def test_orchestrator_and_use_case_share_the_SAME_sources_list() -> None:
    """Las extensiones (nivel 3) se añaden después sobre esa lista sin reconstruir nada."""
    bundle = build_knowledge(
        _global(), _agent(), memory=MagicMock(), embedder=MagicMock(), get_identity=lambda: None
    )
    new = MagicMock(source_id="ext")

    bundle.sources.append(new)

    assert "ext" in bundle.orchestrator.source_ids
    assert bundle.manage._sources is bundle.sources


def test_tools_are_search_and_management() -> None:
    bundle = build_knowledge(
        _global(), _agent(), memory=MagicMock(), embedder=MagicMock(), get_identity=lambda: None
    )

    tools = build_knowledge_tools(bundle, MagicMock())

    assert [type(t) for t in tools] == [KnowledgeSearchTool, KnowledgeAdminTool]


async def test_memory_source_reads_the_agent_and_the_turn_identity() -> None:
    from unittest.mock import AsyncMock

    from inaki.shared.identity import IdentityScope

    memory = MagicMock()
    memory.search_with_scores = AsyncMock(return_value=[])
    bundle = build_knowledge(
        _global(),
        _agent(),
        memory=memory,
        embedder=MagicMock(),
        get_identity=lambda: IdentityScope("user", "alberto"),
    )

    await bundle.sources[0].search([0.1] * 384, 3, 0.0)

    kwargs = memory.search_with_scores.call_args.kwargs
    assert (kwargs["agent_id"], kwargs["channel"], kwargs["chat_id"]) == (
        _agent().id,
        "user",
        "alberto",
    )
