"""El tool loop corrige el alias ANTES de persistir, autorizar y contar fallos."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

from inaki.kernel._tool_loop import run_tool_loop
from inaki.kernel.domain.llm_response import LLMResponse
from inaki.kernel.ports.tool_port import ITool, ToolResult
from inaki.shared.message import Message, Role
from inaki.tools.registry import ToolRegistry


class _Shell(ITool):
    name = "shell_exec"
    aliases = frozenset({"bash"})
    description = "x"
    parameters_schema = {"type": "object", "properties": {"command": {"type": "string"}}}

    def __init__(self, *, privileged: bool = False, success: bool = True) -> None:
        self.requires_operator = privileged
        self.success = success
        self.calls: list[dict] = []

    async def execute(self, **kwargs) -> ToolResult:
        self.calls.append(kwargs)
        return ToolResult(
            tool_name=self.name, output="salida", success=self.success, retryable=False
        )


def _call(name: str, call_id: str = "c1") -> LLMResponse:
    function = {"name": name, "arguments": json.dumps({"command": "ls"})}
    return LLMResponse(
        text_blocks=[],
        tool_calls=[{"id": call_id, "type": "function", "function": function}],
        raw="",
    )


async def _run(tool: _Shell, *responses: LLMResponse, visible: bool, page_in: bool, **kwargs):
    registry = ToolRegistry(AsyncMock())
    registry.register(tool)
    schemas = registry.get_schemas()
    other = {"type": "function", "function": {"name": "otra", "parameters": {}}}
    llm = AsyncMock()
    llm.thinking_active = False
    llm.complete.side_effect = [*responses, LLMResponse.of_text("fin")]
    persisted: list[Message] = []

    async def persist(message: Message) -> None:
        persisted.append(message)

    await run_tool_loop(
        llm=llm,
        tools=registry,
        messages=[Message(role=Role.USER, content="hola")],
        system_prompt="s",
        tool_schemas=schemas if visible else [other],
        page_in_schemas=[*schemas, other] if page_in else None,
        max_iterations=8,
        circuit_breaker_threshold=2,
        agent_id="a",
        persist_message=persist,
        **kwargs,
    )
    return persisted, llm


async def test_alias_runs_the_real_tool_and_history_keeps_the_real_name():
    tool = _Shell()
    response = _call("bash")
    persisted, _ = await _run(tool, response, visible=True, page_in=False)

    assert tool.calls == [{"command": "ls"}]
    assert persisted[0].tool_calls == _call("shell_exec").tool_calls
    assert (persisted[1].content, persisted[1].tool_call_id) == ("salida", "c1")
    # La respuesta del provider no se muta: es de quien la creó.
    assert response.tool_calls == _call("bash").tool_calls


async def test_alias_pages_in_the_schema_of_a_hidden_tool():
    tool = _Shell()
    _, llm = await _run(tool, _call("bash"), visible=False, page_in=True)

    assert len(tool.calls) == 1
    names = [s["function"]["name"] for s in llm.complete.call_args_list[1].kwargs["tools"]]
    assert "shell_exec" in names


async def test_alias_does_not_reach_a_tool_outside_the_subagent_allowlist():
    """Un subagente sin shell que se inventa ``bash`` no la consigue por el alias."""
    tool = _Shell()
    persisted, _ = await _run(tool, _call("bash"), visible=False, page_in=False)

    assert tool.calls == []
    assert persisted[1].tool_ok is False


async def test_alias_does_not_skip_the_operator_privilege():
    tool = _Shell(privileged=True)
    persisted, _ = await _run(tool, _call("bash"), visible=True, page_in=False, operator_turn=False)

    assert tool.calls == []
    assert persisted[1].content.startswith("PRIVILEGIO")


async def test_failures_through_alias_and_real_name_share_the_circuit_breaker():
    tool = _Shell(success=False)
    persisted, _ = await _run(
        tool,
        _call("bash", "1"),
        _call("shell_exec", "2"),
        _call("bash", "3"),
        visible=True,
        page_in=False,
    )

    assert len(tool.calls) == 2
    assert persisted[5].content.startswith("CIRCUIT OPEN")
