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


def _tool(nombre: str = "mixta", rastro=frozenset({"create"}), param="operation") -> ITool:
    class _T(ITool):
        name = nombre
        description = "x"
        parameters_schema = {
            "type": "object",
            "properties": {"operation": {"type": "string", "enum": ["create", "list"]}},
        }
        trace_operations = frozenset(rastro)
        operation_param = param

        async def execute(self, **kwargs) -> ToolResult:
            return ToolResult(tool_name=self.name, output="hecho", success=True)

    return _T()


# --- ITool.leaves_trace ----------------------------------------------------------


def test_sin_trace_operations_no_deja_rastro():
    assert _tool(rastro=frozenset()).leaves_trace({"operation": "create"}) is False


def test_operacion_declarada_deja_rastro_y_la_lectura_no():
    tool = _tool()
    assert tool.leaves_trace({"operation": " Create "}) is True
    assert tool.leaves_trace({"operation": "list"}) is False


def test_operacion_ausente_falla_cerrado():
    assert _tool().leaves_trace({}) is True


# --- ToolRegistry -----------------------------------------------------------------


def test_registry_delega_en_la_tool():
    registry = ToolRegistry(AsyncMock())
    registry.register(_tool())
    assert registry.leaves_trace("mixta", {"operation": "create"}) is True
    assert registry.leaves_trace("mixta", {"operation": "list"}) is False
    assert registry.leaves_trace("no_existe", {"operation": "create"}) is False


def test_registry_rechaza_trace_operations_sin_operation_param():
    with pytest.raises(ValueError, match="sin_param"):
        ToolRegistry(AsyncMock()).register(_tool("sin_param", param=None))


def test_registry_rechaza_trace_operations_fuera_del_enum():
    with pytest.raises(ValueError, match="borrar"):
        ToolRegistry(AsyncMock()).register(_tool(rastro=frozenset({"borrar"})))


# --- run_tool_loop(sin_rastro=) ---------------------------------------------------


def _tools_mock(deja_rastro: bool) -> MagicMock:
    tools = MagicMock()
    tools.requires_operator = MagicMock(return_value=False)
    tools.leaves_trace = MagicMock(return_value=deja_rastro)
    tools.operation_of = MagicMock(return_value="create")
    tools.execute = AsyncMock(
        return_value=ToolResult(tool_name="memory", output="ok", success=True)
    )
    return tools


def _llm_que_llama(tool: str = "memory") -> AsyncMock:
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


async def _correr(tools, sin_rastro: bool) -> list[Message]:
    trace: list[Message] = []
    await run_tool_loop(
        llm=_llm_que_llama(),
        tools=tools,
        messages=[Message(role=Role.USER, content="guardá esto")],
        system_prompt="x",
        tool_schemas=[],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="a",
        tool_trace=trace,
        sin_rastro=sin_rastro,
    )
    return trace


async def test_turno_sin_rastro_rechaza_la_operacion_sin_ejecutarla():
    tools = _tools_mock(deja_rastro=True)
    trace = await _correr(tools, sin_rastro=True)

    tools.execute.assert_not_awaited()
    resultado = next(m for m in trace if m.role == Role.TOOL)
    assert "memory" in resultado.content
    assert "create" in resultado.content
    assert "NO la vuelvas a llamar" in resultado.content


async def test_turno_sin_rastro_ejecuta_lo_que_no_deja_rastro():
    tools = _tools_mock(deja_rastro=False)
    await _correr(tools, sin_rastro=True)
    tools.execute.assert_awaited_once()


async def test_turno_normal_no_consulta_el_rastro():
    tools = _tools_mock(deja_rastro=True)
    await _correr(tools, sin_rastro=False)
    tools.execute.assert_awaited_once()
    tools.leaves_trace.assert_not_called()
