"""``IIntermediateSink.tool_started`` / ``tool_finished``: el kernel AVISA, el canal decide.

El canal gateway muestra "process_photo · en curso" mientras la tool corre. El kernel
no sabe qué canal lo escucha (invariante ``kernel-limpio``): solo avisa alrededor de
cada ejecución real, y los wrappers del turno reenvían el aviso al sink del canal.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

from inaki.kernel._tool_loop import run_tool_loop
from inaki.kernel._turn_pipeline import PersistingIntermediateSink, RecordingIntermediateSink
from inaki.kernel.domain.llm_response import LLMResponse
from inaki.kernel.ports.channel_port import IIntermediateSink, NullIntermediateSink
from inaki.kernel.ports.tool_port import ToolResult
from inaki.shared.message import Message, Role


class _RecordingSink(IIntermediateSink):
    def __init__(self) -> None:
        self.events: list[tuple] = []

    async def emit(self, text: str) -> None:
        self.events.append(("emit", text))

    async def tool_started(self, name: str) -> None:
        self.events.append(("started", name))

    async def tool_finished(self, name: str, ok: bool) -> None:
        self.events.append(("finished", name, ok))


def _llm(*names: str) -> AsyncMock:
    llm = AsyncMock()
    llm.thinking_active = False
    llm.complete = AsyncMock(
        side_effect=[
            LLMResponse(
                text_blocks=["voy"],
                tool_calls=[
                    {
                        "id": f"call_{i}",
                        "type": "function",
                        "function": {"name": n, "arguments": json.dumps({})},
                    }
                    for i, n in enumerate(names)
                ],
                raw="",
            ),
            LLMResponse.of_text("fin"),
        ]
    )
    return llm


def _tools(ok: bool = True, privileged: str | None = None) -> MagicMock:
    tools = MagicMock()
    tools.requires_operator = MagicMock(side_effect=lambda n, kw: n == privileged)
    tools.operation_of = MagicMock(return_value=None)
    tools.execute = AsyncMock(return_value=ToolResult(tool_name="x", output="r", success=ok))
    return tools


async def _run(sink, tools, *names: str, trace: list[Message] | None = None) -> None:
    await run_tool_loop(
        llm=_llm(*names),
        tools=tools,
        messages=[Message(role=Role.USER, content="hola")],
        system_prompt="x",
        tool_schemas=[],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="a",
        intermediate_sink=sink,
        tool_trace=trace,
    )


async def test_loop_notifies_start_and_end_of_each_tool_in_order():
    sink = _RecordingSink()
    await _run(sink, _tools(), "process_photo", "web_search")

    assert sink.events == [
        ("emit", "voy"),
        ("started", "process_photo"),
        ("finished", "process_photo", True),
        ("started", "web_search"),
        ("finished", "web_search", True),
    ]


async def test_failing_tool_is_notified_with_ok_false():
    sink = _RecordingSink()
    await _run(sink, _tools(ok=False), "web_search")
    assert ("finished", "web_search", False) in sink.events


async def test_tool_message_keeps_how_it_ended():
    """También la rechazada, que no corre ni se avisa: el historial dice que no salió bien."""
    for tools, name, expected in (
        (_tools(), "web_search", True),
        (_tools(ok=False), "web_search", False),
        (_tools(privileged="config"), "config", False),
    ):
        trace: list[Message] = []
        await _run(_RecordingSink(), tools, name, trace=trace)
        assert [m.tool_ok for m in trace if m.role is Role.TOOL] == [expected]


async def test_rejected_tool_is_not_notified_because_it_does_not_run():
    sink = _RecordingSink()
    await _run(sink, _tools(privileged="config"), "config")
    assert [e for e in sink.events if e[0] != "emit"] == []


async def test_port_default_is_no_op():
    sink = NullIntermediateSink()
    await sink.tool_started("x")
    await sink.tool_finished("x", True)


async def test_turn_wrappers_forward_notifications():
    for wrap in (
        lambda s: RecordingIntermediateSink(s),
        lambda s: PersistingIntermediateSink(s, AsyncMock()),
    ):
        inner = _RecordingSink()
        sink = wrap(inner)
        await sink.tool_started("process_photo")
        await sink.tool_finished("process_photo", True)
        assert inner.events == [
            ("started", "process_photo"),
            ("finished", "process_photo", True),
        ]
