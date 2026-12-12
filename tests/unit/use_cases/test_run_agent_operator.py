"""``RunAgentUseCase.execute(es_operador=)`` — la señal de operador entra por ``execute()``.

La señal es un kwarg explícito (default False), NO un campo de ``ChannelContext`` ni un
ContextVar: así un hijo delegado (one-shot) no hereda el privilegio del turno padre.
"""

from unittest.mock import AsyncMock, patch

import pytest

from inaki.app.settings import build_run_agent_settings
from inaki.kernel.domain.llm_response import LLMResponse
from inaki.kernel.ports.turn_tracer_port import ITurnTracer
from inaki.kernel.run_agent import RunAgentUseCase


class _SpyTracer(ITurnTracer):
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def bind(self, **context: object) -> ITurnTracer:
        return self

    def trace(self, event: str, **fields: object) -> None:
        self.events.append((event, fields))


@pytest.fixture
def build(
    agent_config, mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools
):
    def _build(tracer: ITurnTracer | None = None) -> RunAgentUseCase:
        return RunAgentUseCase(
            llm=mock_llm,
            memory=mock_memory,
            embedder=mock_embedder,
            skills=mock_skills,
            history=mock_history,
            tools=mock_tools,
            settings=build_run_agent_settings(agent_config),
            tracer=tracer,
        )

    return _build


async def test_is_operator_true_reaches_tool_loop(build):
    uc = build()
    with patch("inaki.kernel.run_agent.run_tool_loop", new=AsyncMock(return_value="ok")) as loop:
        await uc.execute("hola", is_operator=True)

    assert loop.call_args.kwargs["operator_turn"] is True


async def test_is_operator_default_is_false(build):
    uc = build()
    with patch("inaki.kernel.run_agent.run_tool_loop", new=AsyncMock(return_value="ok")) as loop:
        await uc.execute("hola")

    assert loop.call_args.kwargs["operator_turn"] is False


async def test_turn_start_traces_is_operator(build, mock_llm):
    mock_llm.complete.return_value = LLMResponse.of_text("ok")
    spy = _SpyTracer()
    uc = build(spy)

    await uc.execute("hola", is_operator=True)
    await uc.execute("hola")

    starts = [fields for event, fields in spy.events if event == "turn.start"]
    assert [i["is_operator"] for i in starts] == [True, False]
