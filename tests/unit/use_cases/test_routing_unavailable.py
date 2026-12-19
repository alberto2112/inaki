"""Tests — tools no disponibles en el turno (feature ``per-agent-device-tools`` de la app, S6).

Una tool puede decir que no sirve en ESTE turno (``ITool.available``), p. ej. una tool de
dispositivo que ningún teléfono conectado del usuario otorgó a este agente. El kernel la
deja fuera de los schemas del turno por todos los caminos (routing activo, inactivo,
bypass, pinneadas, ``tools_override``, page-in y subagentes). Ocultarla no protege nada:
la ejecución la sigue rechazando por su cuenta.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from inaki.kernel._turn_pipeline import run_semantic_routing
from inaki.kernel.domain.agent_settings import OneShotSettings, RunAgentSettings
from inaki.kernel.domain.conversation_state import ConversationState
from inaki.kernel.domain.llm_response import LLMResponse
from inaki.kernel.ports.tool_port import ITool, ToolResult
from inaki.kernel.run_agent import RunAgentUseCase
from inaki.kernel.run_agent_one_shot import RunAgentOneShotUseCase

HIDDEN = frozenset({"notify", "delegate"})


def _schema(name: str) -> dict:
    return {"type": "function", "function": {"name": name, "description": f"{name} desc"}}


def _names(schemas: list[dict]) -> list[str]:
    return [sch["function"]["name"] for sch in schemas]


def _settings(**overrides: Any) -> RunAgentSettings:
    base: dict[str, Any] = dict(
        agent_id="test",
        tools_min_tools=3,
        tools_top_k=3,
        skills_min_skills=100,
        tools_pinned=frozenset({"delegate"}),
        min_words_threshold=0,
    )
    base.update(overrides)
    return RunAgentSettings(**base)


def _ports(all_tools: list[str], routed: list[str]):
    embedder = AsyncMock()
    embedder.embed_query = AsyncMock(return_value=[0.1] * 384)
    skills = AsyncMock()
    skills.list_all = AsyncMock(return_value=[])
    tools = MagicMock()
    tools.get_schemas = MagicMock(return_value=[_schema(n) for n in all_tools])
    tools.get_schemas_relevant = AsyncMock(return_value=[_schema(n) for n in routed])
    tools.unavailable_names = MagicMock(return_value=HIDDEN)
    return embedder, skills, tools


ALL = ["web_search", "notify", "read_file", "send_sms", "delegate"]


async def _route(settings: RunAgentSettings, routed: list[str], **kwargs: Any):
    embedder, skills, tools = _ports(ALL, routed)
    return await run_semantic_routing(
        query="mandame una notificación al móvil",
        prev_state=kwargs.pop("prev_state", ConversationState()),
        settings=settings,
        embedder=embedder,
        skills=skills,
        tools=tools,
        tools_override=kwargs.pop("tools_override", None),
        **kwargs,
    )


async def test_active_routing_drops_unavailable_tools_and_pinned_ones_too() -> None:
    outcome = await _route(_settings(), ["notify", "web_search", "send_sms"])

    assert sorted(_names(outcome.tool_schemas)) == ["send_sms", "web_search"]
    assert outcome.unavailable_tools == HIDDEN


async def test_inactive_routing_drops_unavailable_tools() -> None:
    outcome = await _route(_settings(tools_min_tools=100), [])

    assert _names(outcome.tool_schemas) == ["web_search", "read_file", "send_sms"]


async def test_sticky_bypass_drops_unavailable_tools() -> None:
    prev = ConversationState(sticky_tools={"notify": 2, "read_file": 2})

    outcome = await _route(_settings(), [], prev_state=prev, skip_routing=True)

    assert _names(outcome.tool_schemas) == ["read_file"]


async def test_tools_override_also_drops_unavailable_tools() -> None:
    outcome = await _route(
        _settings(), [], tools_override=[_schema("notify"), _schema("read_file")]
    )

    assert _names(outcome.tool_schemas) == ["read_file"]


def _tool_call(name: str) -> LLMResponse:
    return LLMResponse(
        text_blocks=[],
        tool_calls=[{"function": {"name": name, "arguments": json.dumps({})}}],
        raw="",
    )


async def test_page_in_never_shows_an_unavailable_tool_but_execution_still_decides(
    mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools
) -> None:
    mock_skills.list_all.return_value = []
    mock_tools.get_schemas.return_value = [_schema(n) for n in ALL]
    mock_tools.unavailable_names.return_value = HIDDEN
    mock_tools.execute = AsyncMock(
        return_value=ToolResult(
            tool_name="notify", output='{"error": "not_granted"}', success=False
        )
    )
    mock_llm.complete.side_effect = [_tool_call("notify"), LLMResponse.of_text("listo")]
    mock_history.load_state.return_value = ConversationState()
    uc = RunAgentUseCase(
        llm=mock_llm,
        memory=mock_memory,
        embedder=mock_embedder,
        skills=mock_skills,
        history=mock_history,
        tools=mock_tools,
        settings=_settings(tools_min_tools=100),
    )

    assert await uc.execute("avisame en el móvil") == "listo"

    first, second = (c.kwargs["tools"] for c in mock_llm.complete.await_args_list)
    assert "notify" not in _names(first)
    assert "notify" not in _names(second)
    mock_tools.execute.assert_awaited_once()
    call = mock_tools.execute.await_args
    assert call is not None and call.args[0] == "notify"


async def test_delegated_child_does_not_see_unavailable_tools() -> None:
    tools = MagicMock()
    tools.get_schemas.return_value = [_schema(n) for n in ALL]
    tools.unavailable_names.return_value = HIDDEN
    tools.requires_operator.return_value = False
    llm = AsyncMock()
    llm.complete.return_value = LLMResponse.of_text("hecho")
    uc = RunAgentOneShotUseCase(
        llm=llm,
        tools=tools,
        settings=OneShotSettings(agent_id="child", system_prompt="p", circuit_breaker_threshold=2),
    )

    with patch("inaki.kernel.run_agent_one_shot.run_tool_loop", new_callable=AsyncMock) as loop:
        loop.return_value = "hecho"
        await uc.execute(task="t", system_prompt="p", max_iterations=3, timeout_seconds=5)

    assert loop.await_args is not None
    sent = _names(loop.await_args.kwargs["tool_schemas"])
    assert "notify" not in sent
    assert "web_search" in sent


class _Tool(ITool):
    def __init__(self, name: str, available: bool | None = None) -> None:
        self.name = name
        self.description = name
        self.parameters_schema = {"type": "object", "properties": {}}
        self._available = available

    def available(self) -> bool:
        return True if self._available is None else self._available

    async def execute(self, **kwargs: Any) -> ToolResult:
        return ToolResult(tool_name=self.name, output="", success=True)


def test_a_tool_is_available_by_default() -> None:
    class Plain(ITool):
        name = "plain"
        description = "d"
        parameters_schema: dict = {"type": "object", "properties": {}}

        async def execute(self, **kwargs: Any) -> ToolResult:
            return ToolResult(tool_name=self.name, output="", success=True)

    assert Plain().available() is True


def test_registry_lists_the_tools_that_are_not_available_this_turn() -> None:
    from inaki.tools.registry import ToolRegistry

    registry = ToolRegistry(embedder=MagicMock())
    registry.register(_Tool("web_search"))
    registry.register(_Tool("notify", available=False))
    registry.register(_Tool("send_sms", available=False))

    assert registry.unavailable_names() == frozenset({"notify", "send_sms"})
