"""Operaciones que dejan rastro fuera de la conversación (``ITool.trace_operations``).

Gemelo de ``requires_operator``: la tool DECLARA qué deja rastro, el canal decide si
el turno puede dejarlo (un turno efímero no) y el kernel lo HACE CUMPLIR al ejecutar.
Ocultar la tool con ``tools_override`` no alcanza: ``ToolRegistry.execute`` ejecuta
cualquier tool por nombre.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from inaki.kernel._tool_loop import run_tool_loop
from inaki.kernel.domain.llm_response import LLMResponse
from inaki.kernel.ports.tool_port import ITool, ToolResult
from inaki.shared.message import Message, Role
from inaki.tools.registry import ToolRegistry


def _tool(tool_name: str = "mixta", trace=frozenset({"create"}), param="operation") -> ITool:
    class _T(ITool):
        name = tool_name
        description = "x"
        parameters_schema = {
            "type": "object",
            "properties": {"operation": {"type": "string", "enum": ["create", "list"]}},
        }
        trace_operations = frozenset(trace)
        operation_param = param

        async def execute(self, **kwargs) -> ToolResult:
            return ToolResult(tool_name=self.name, output="hecho", success=True)

    return _T()


# --- ITool.leaves_trace ----------------------------------------------------------


def test_without_trace_operations_no_leaves_trace():
    assert _tool(trace=frozenset()).leaves_trace({"operation": "create"}) is False


def test_operation_declared_leaves_trace_and_read_no():
    tool = _tool()
    assert tool.leaves_trace({"operation": " Create "}) is True
    assert tool.leaves_trace({"operation": "list"}) is False


def test_operation_missing_fails_closed():
    assert _tool().leaves_trace({}) is True


# --- ToolRegistry -----------------------------------------------------------------


def test_registry_delegates_tool():
    registry = ToolRegistry(AsyncMock())
    registry.register(_tool())
    assert registry.leaves_trace("mixta", {"operation": "create"}) is True
    assert registry.leaves_trace("mixta", {"operation": "list"}) is False
    assert registry.leaves_trace("no_existe", {"operation": "create"}) is False


def test_registry_rejects_trace_operations_without_operation_param():
    with pytest.raises(ValueError, match="sin_param"):
        ToolRegistry(AsyncMock()).register(_tool("sin_param", param=None))


def test_registry_rejects_trace_operations_outside_enum():
    with pytest.raises(ValueError, match="borrar"):
        ToolRegistry(AsyncMock()).register(_tool(trace=frozenset({"borrar"})))


# --- run_tool_loop(sin_rastro=) ---------------------------------------------------


def _tools_mock(leaves_trace: bool) -> MagicMock:
    tools = MagicMock()
    tools.requires_operator = MagicMock(return_value=False)
    tools.leaves_trace = MagicMock(return_value=leaves_trace)
    tools.operation_of = MagicMock(return_value="create")
    tools.execute = AsyncMock(
        return_value=ToolResult(tool_name="memory", output="ok", success=True)
    )
    return tools


def _llm_that_calls(tool: str = "memory") -> AsyncMock:
    llm = AsyncMock()
    llm.thinking_active = False
    llm.complete = AsyncMock(
        side_effect=[
            LLMResponse(
                text_blocks=[],
                tool_calls=[
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": tool,
                            "arguments": json.dumps({"operation": "create"}),
                        },
                    }
                ],
                raw="",
            ),
            LLMResponse.of_text("fin"),
        ]
    )
    return llm


async def _run(tools, without_trace: bool) -> list[Message]:
    trace: list[Message] = []
    await run_tool_loop(
        llm=_llm_that_calls(),
        tools=tools,
        messages=[Message(role=Role.USER, content="guardá esto")],
        system_prompt="x",
        tool_schemas=[],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="a",
        tool_trace=trace,
        without_trace=without_trace,
    )
    return trace


async def test_turn_without_trace_rejects_operation_without_running_it():
    tools = _tools_mock(leaves_trace=True)
    trace = await _run(tools, without_trace=True)

    tools.execute.assert_not_awaited()
    result = next(m for m in trace if m.role == Role.TOOL)
    assert "memory" in result.content
    assert "create" in result.content
    assert "NO la vuelvas a llamar" in result.content


async def test_turn_without_trace_runs_no_leaves_trace():
    tools = _tools_mock(leaves_trace=False)
    await _run(tools, without_trace=True)
    tools.execute.assert_awaited_once()


async def test_turn_normal_no_queries_trace():
    tools = _tools_mock(leaves_trace=True)
    await _run(tools, without_trace=False)
    tools.execute.assert_awaited_once()
    tools.leaves_trace.assert_not_called()
