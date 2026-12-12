"""El tool loop emite trazas en cada llamada al LLM y en cada tool — sin cambiar el flujo."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from inaki.kernel.domain.llm_response import LLMResponse
from inaki.kernel.ports.tool_port import ToolResult
from inaki.kernel.ports.turn_tracer_port import ITurnTracer
from inaki.kernel._tool_loop import run_tool_loop
from inaki.shared.message import Message, Role


class SpyTracer(ITurnTracer):
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def bind(self, **context: object) -> ITurnTracer:
        return self

    def trace(self, event: str, **fields: object) -> None:
        self.events.append((event, fields))


def _tool_call(name: str, args: str = "{}") -> dict:
    return {"id": f"call-{name}", "function": {"name": name, "arguments": args}}


async def test_traces_llm_and_tools_in_order() -> None:
    llm = MagicMock()
    llm.thinking_active = False
    llm.complete = AsyncMock(
        side_effect=[
            LLMResponse(text_blocks=["busco"], tool_calls=[_tool_call("web_search", '{"q": "x"}')]),
            LLMResponse.of_text("listo"),
        ]
    )
    tools = MagicMock()
    tools.requires_operator = MagicMock(return_value=False)  # sin tools privilegiadas
    tools.execute = AsyncMock(
        return_value=ToolResult(tool_name="web_search", output="resultado", success=True)
    )
    spy = SpyTracer()

    response = await run_tool_loop(
        llm=llm,
        tools=tools,
        messages=[Message(role=Role.USER, content="hola")],
        system_prompt="sp",
        tool_schemas=[{"function": {"name": "web_search"}}],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="a",
        tracer=spy,
    )

    assert response == "listo"
    assert [e for e, _ in spy.events] == [
        "llm.response",
        "tool.call",
        "tool.result",
        "llm.response",
    ]
    first = spy.events[0][1]
    assert first["iteration"] == 0 and first["tool_calls"] == ["web_search"]
    call = spy.events[1][1]
    assert call["tool"] == "web_search" and call["args"] == {"q": "x"}
    result = spy.events[2][1]
    assert result["success"] is True and result["output"] == "resultado"


async def test_without_tracer_nothing_changes() -> None:
    llm = MagicMock()
    llm.thinking_active = False
    llm.complete = AsyncMock(return_value=LLMResponse.of_text("ok"))

    response = await run_tool_loop(
        llm=llm,
        tools=MagicMock(),
        messages=[Message(role=Role.USER, content="hola")],
        system_prompt="sp",
        tool_schemas=[],
        max_iterations=1,
        circuit_breaker_threshold=3,
        agent_id="a",
    )

    assert response == "ok"
