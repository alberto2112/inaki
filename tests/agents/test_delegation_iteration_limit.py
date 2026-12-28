"""Un hijo que agota sus iteraciones entrega un informe parcial, no un error pelado.

Incidente 2026-12-28: una delegación síncrona gastó 128 iteraciones y el padre recibió 168
caracteres de error; nada de lo investigado le llegó y relanzó la tarea entera.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from inaki.agents.delegation.background_queue import BackgroundDelegationQueueAdapter
from inaki.agents.delegation.delegate_tool import DelegateTool
from inaki.kernel._tool_loop import run_tool_loop
from inaki.kernel.domain.llm_response import LLMResponse
from inaki.kernel.ports.tool_port import ToolResult
from inaki.shared.errors import ToolLoopMaxIterationsError
from inaki.shared.message import Message, Role

_REPORT = (
    '```json\n{"status": "success", "summary": "dos de tres fuentes", '
    '"details": "HALLAZGOS PARCIALES", "reason": null}\n```'
)


def _call(text: str = "") -> LLMResponse:
    return LLMResponse(
        text_blocks=[text] if text else [],
        tool_calls=[{"id": "c1", "function": {"name": "search", "arguments": "{}"}}],
        raw="",
    )


class _Llm:
    """Llama tools mientras se las ofrezcan; sin tools, devuelve ``closing``."""

    thinking_active = False

    def __init__(self, closing: str | Exception, text: str = "voy a buscar otra cosa") -> None:
        self._closing = closing
        self._text = text
        self.calls: list[tuple[list[Message], bool]] = []

    async def complete(self, messages, system_prompt, tools=None):  # noqa: ANN001, ARG002
        self.calls.append((list(messages), tools is not None))
        if tools is not None:
            return _call(self._text)
        if isinstance(self._closing, Exception):
            raise self._closing
        return LLMResponse.of_text(self._closing)


async def _run(llm: _Llm, iterations: int, **kwargs) -> ToolLoopMaxIterationsError:
    tools = AsyncMock()
    tools.requires_operator = MagicMock(return_value=False)
    tools.unavailable_names = MagicMock(return_value=[])
    tools.execute.return_value = ToolResult(tool_name="search", output="dato", success=True)
    with pytest.raises(ToolLoopMaxIterationsError) as info:
        await run_tool_loop(
            llm=llm,  # type: ignore[arg-type]
            tools=tools,
            messages=[Message(role=Role.USER, content="investigá")],
            system_prompt="p",
            tool_schemas=[{"function": {"name": "search"}}],
            max_iterations=iterations,
            circuit_breaker_threshold=99,
            agent_id="r",
            **kwargs,
        )
    return info.value


def _notices(messages: list[Message]) -> list[str]:
    return [m.content for m in messages if m.role is Role.USER and "iterations left" in m.content]


async def test_the_child_is_warned_once_near_the_limit() -> None:
    llm = _Llm(_REPORT)
    await _run(llm, 30, close_at_limit=True)

    first = next(i for i, (messages, _) in enumerate(llm.calls) if _notices(messages))
    assert first == 27  # quedan 3 de 30, contando esa llamada
    assert "3 iterations left" in _notices(llm.calls[first][0])[0]
    assert len(_notices(llm.calls[-1][0])) == 1


async def test_a_single_iteration_budget_is_not_warned() -> None:
    llm = _Llm(_REPORT)
    await _run(llm, 1, close_at_limit=True)
    assert _notices(llm.calls[-1][0]) == []


async def test_the_limit_asks_for_a_report_even_if_the_last_step_had_text() -> None:
    llm = _Llm(_REPORT)
    exc = await _run(llm, 3, close_at_limit=True)

    assert exc.closing_report == _REPORT
    assert exc.last_response == _REPORT
    messages, with_tools = llm.calls[-1]
    assert len(llm.calls) == 4 and not with_tools
    assert messages[-1].role is Role.USER  # el pedido de cierre


async def test_a_failed_closing_call_keeps_the_last_text() -> None:
    exc = await _run(_Llm(RuntimeError("caído")), 3, close_at_limit=True)
    assert exc.closing_report == ""
    assert exc.last_response == "voy a buscar otra cosa"


async def test_the_notices_stay_out_of_the_transcript() -> None:
    trace: list[Message] = []
    await _run(_Llm(_REPORT), 5, close_at_limit=True, tool_trace=trace)
    assert all(m.role is not Role.USER for m in trace)


async def test_other_turns_do_not_change() -> None:
    llm = _Llm(_REPORT)
    exc = await _run(llm, 3)
    assert len(llm.calls) == 3  # sin llamada de cierre: la última vuelta trajo texto
    assert exc.closing_report == ""
    assert not any(_notices(messages) for messages, _ in llm.calls)


# --- lo que recibe el padre ---------------------------------------------------------------


def _child(exc: Exception) -> MagicMock:
    child = MagicMock()
    child.system_prompt = "hijo"
    child.execute = AsyncMock(side_effect=exc)
    return child


async def _delegate_sync(exc: Exception) -> tuple[ToolResult, MagicMock]:
    child = _child(exc)
    tool = DelegateTool(
        build_child=lambda agent_id: child,
        allowed_targets=[],
        max_iterations_per_sub=128,
        timeout_seconds=60,
        caller_agent_id="inaki",
        caller_container=MagicMock(),
    )
    return await tool.execute(wait=True, agent_id="r", task="investigá"), child


async def test_sync_parent_receives_the_partial_report_marked_incomplete() -> None:
    result, child = await _delegate_sync(
        ToolLoopMaxIterationsError(_REPORT, closing_report=_REPORT)
    )

    payload = json.loads(result.output)
    assert child.execute.call_args.kwargs["close_at_limit"] is True
    assert result.success is False
    assert payload["status"] == "failed"
    assert payload["reason"] == "max_iterations_exceeded"
    assert "INCOMPLETE" in payload["summary"] and "dos de tres fuentes" in payload["summary"]
    assert payload["details"] == "HALLAZGOS PARCIALES"


async def test_sync_report_without_the_json_block_is_not_lost() -> None:
    result, _ = await _delegate_sync(
        ToolLoopMaxIterationsError("encontré A", closing_report="encontré A")
    )
    payload = json.loads(result.output)
    assert payload["reason"] == "max_iterations_exceeded"
    assert payload["details"] == "encontré A"


async def test_sync_without_a_report_stays_a_plain_failure() -> None:
    result, _ = await _delegate_sync(ToolLoopMaxIterationsError("voy a buscar"))
    payload = json.loads(result.output)
    assert payload["details"] is None and "INCOMPLETE" not in payload["summary"]


async def test_background_parent_receives_the_partial_report() -> None:
    child = _child(ToolLoopMaxIterationsError(_REPORT, closing_report=_REPORT))
    delivered: list[str] = []

    async def dispatch(**kwargs) -> str:
        delivered.append(kwargs["prompt"])
        return "ok"

    dispatcher = MagicMock()
    dispatcher.dispatch = dispatch
    queue = BackgroundDelegationQueueAdapter(
        dispatcher=dispatcher, one_shot_resolver=lambda caller, target: child
    )
    await queue.start()
    try:
        await queue.enqueue(
            caller_agent_id="inaki",
            target_agent_id="r",
            prompt="investigá",
            system_prompt=None,
            channel="telegram",
            chat_id="42",
            max_iterations=128,
            timeout_seconds=30,
        )
        for _ in range(200):
            if delivered:
                break
            await asyncio.sleep(0.01)
    finally:
        await queue.stop()

    assert child.execute.call_args.kwargs["close_at_limit"] is True
    assert len(delivered) == 1
    assert "failed (max_iterations)" in delivered[0]
    assert "INCOMPLETE" in delivered[0] and "HALLAZGOS PARCIALES" in delivered[0]
    assert "last step" not in delivered[0]  # sería el mismo informe, recortado
