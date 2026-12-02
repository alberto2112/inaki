"""``IIntermediateSink.tool_started`` / ``tool_finished``: el kernel AVISA, el canal decide.

El canal Android muestra "process_photo · en curso" mientras la tool corre. El kernel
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


class _SinkQueAnota(IIntermediateSink):
    def __init__(self) -> None:
        self.eventos: list[tuple] = []

    async def emit(self, text: str) -> None:
        self.eventos.append(("emit", text))

    async def tool_started(self, name: str) -> None:
        self.eventos.append(("started", name))

    async def tool_finished(self, name: str, ok: bool) -> None:
        self.eventos.append(("finished", name, ok))


def _llm(*nombres: str) -> AsyncMock:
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
                    for i, n in enumerate(nombres)
                ],
                raw="",
            ),
            LLMResponse.of_text("fin"),
        ]
    )
    return llm


def _tools(ok: bool = True, privilegiada: str | None = None) -> MagicMock:
    tools = MagicMock()
    tools.requires_operator = MagicMock(side_effect=lambda n, kw: n == privilegiada)
    tools.operation_of = MagicMock(return_value=None)
    tools.execute = AsyncMock(return_value=ToolResult(tool_name="x", output="r", success=ok))
    return tools


async def _correr(sink, tools, *nombres: str) -> None:
    await run_tool_loop(
        llm=_llm(*nombres),
        tools=tools,
        messages=[Message(role=Role.USER, content="hola")],
        system_prompt="x",
        tool_schemas=[],
        max_iterations=5,
        circuit_breaker_threshold=3,
        agent_id="a",
        intermediate_sink=sink,
    )


async def test_el_loop_avisa_inicio_y_fin_de_cada_tool_en_orden():
    sink = _SinkQueAnota()
    await _correr(sink, _tools(), "process_photo", "web_search")

    assert sink.eventos == [
        ("emit", "voy"),
        ("started", "process_photo"),
        ("finished", "process_photo", True),
        ("started", "web_search"),
        ("finished", "web_search", True),
    ]


async def test_una_tool_que_falla_se_avisa_con_ok_false():
    sink = _SinkQueAnota()
    await _correr(sink, _tools(ok=False), "web_search")
    assert ("finished", "web_search", False) in sink.eventos


async def test_una_tool_rechazada_no_se_avisa_porque_no_corre():
    sink = _SinkQueAnota()
    await _correr(sink, _tools(privilegiada="config"), "config")
    assert [e for e in sink.eventos if e[0] != "emit"] == []


async def test_el_default_del_port_es_no_op():
    sink = NullIntermediateSink()
    await sink.tool_started("x")
    await sink.tool_finished("x", True)


async def test_los_wrappers_del_turno_reenvian_los_avisos():
    for envolver in (
        lambda s: RecordingIntermediateSink(s),
        lambda s: PersistingIntermediateSink(s, AsyncMock()),
    ):
        interno = _SinkQueAnota()
        sink = envolver(interno)
        await sink.tool_started("process_photo")
        await sink.tool_finished("process_photo", True)
        assert interno.eventos == [
            ("started", "process_photo"),
            ("finished", "process_photo", True),
        ]
