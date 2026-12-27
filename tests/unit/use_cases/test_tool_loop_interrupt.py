"""El /stop interrumpe la tool EN MARCHA (feature ``stop-interrupts-tools``).

Solo las que se declaran interrumpibles (``ITool.interruptible``): el loop espera a la vez
la tool y el /stop. Las demás terminan solas y el corte llega después, como siempre.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from unittest.mock import AsyncMock, MagicMock

import pytest

from inaki.agents.scope_registry import InMemoryScopeRegistryAdapter
from inaki.kernel import _tool_loop
from inaki.kernel._tool_loop import (
    _CANCELLED_TOOL_RESULT,
    _INTERRUPTED_TOOL_RESULT,
    run_tool_loop,
)
from inaki.kernel.domain.llm_response import LLMResponse
from inaki.kernel.ports.scope_registry_port import Scope
from inaki.kernel.ports.tool_port import ToolResult
from inaki.shared.message import Message, Role

_SCOPE: Scope = ("agent1", "gateway", "s1")


class _Turn:
    """Un turno con un batch de tools (``names``) y su cierre, sobre un registry real."""

    def __init__(
        self,
        tool: Callable[[], Awaitable[ToolResult]],
        *,
        interruptible: bool = True,
        names: tuple[str, ...] = ("slow",),
    ) -> None:
        self.registry = InMemoryScopeRegistryAdapter()
        self.running = asyncio.Event()
        self.executed: list[str] = []
        self.trace: list[Message] = []
        self.sink = AsyncMock()
        self._names = names

        async def execute(tool_name, args, *, operator):
            self.executed.append(tool_name)
            self.running.set()
            return await tool()

        self.tools = MagicMock()
        self.tools.requires_operator.return_value = False
        self.tools.interruptible.return_value = interruptible
        self.tools.execute = execute

    def start(self) -> asyncio.Task[str]:
        return asyncio.create_task(self._run())

    async def _run(self) -> str:
        await self.registry.try_mark_busy(_SCOPE)
        llm = AsyncMock()
        llm.thinking_active = False
        llm.complete = AsyncMock(
            side_effect=[
                LLMResponse(
                    text_blocks=[],
                    tool_calls=[
                        {"id": f"c{i}", "function": {"name": n, "arguments": json.dumps({})}}
                        for i, n in enumerate(self._names)
                    ],
                    raw="",
                ),
                LLMResponse.of_text("Resumen"),
            ]
        )
        self.llm = llm
        return await run_tool_loop(
            llm=llm,
            tools=self.tools,
            messages=[Message(role=Role.USER, content="dale")],
            system_prompt="x",
            tool_schemas=[],
            max_iterations=5,
            circuit_breaker_threshold=3,
            agent_id="agent1",
            scope=_SCOPE,
            scope_registry=self.registry,
            tool_trace=self.trace,
            intermediate_sink=self.sink,
        )

    async def stop(self) -> None:
        await asyncio.wait_for(self.running.wait(), timeout=1)
        assert await self.registry.request_cancel(_SCOPE)

    @property
    def tool_results(self) -> list[str]:
        return [m.content for m in self.trace if m.role == Role.TOOL]


async def test_stop_interrupts_running_tool_and_wraps_up():
    cleaned = asyncio.Event()

    async def slow() -> ToolResult:
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()
        raise AssertionError("inalcanzable")

    turn = _Turn(slow, names=("slow", "next"))
    task = turn.start()
    await turn.stop()

    assert await asyncio.wait_for(task, timeout=1) == "Resumen"
    assert cleaned.is_set()
    assert turn.executed == ["slow"]
    assert turn.tool_results == [_INTERRUPTED_TOOL_RESULT, _CANCELLED_TOOL_RESULT]
    assert [m.tool_ok for m in turn.trace if m.role == Role.TOOL] == [False, False]
    turn.sink.tool_finished.assert_awaited_once_with("slow", False)
    assert turn.llm.complete.await_args.kwargs["tools"] is None


async def test_stop_waits_for_a_tool_that_is_not_interruptible():
    release = asyncio.Event()

    async def write() -> ToolResult:
        await release.wait()
        return ToolResult(tool_name="slow", output="escrito", success=True)

    turn = _Turn(write, interruptible=False)
    task = turn.start()
    await turn.stop()
    await asyncio.sleep(0.02)
    assert not task.done()

    release.set()
    assert await asyncio.wait_for(task, timeout=1) == "Resumen"
    assert turn.tool_results == ["escrito"]


async def test_tool_that_ends_together_with_the_stop_keeps_its_result():
    turn: _Turn

    async def finishes() -> ToolResult:
        await turn.registry.request_cancel(_SCOPE)
        return ToolResult(tool_name="slow", output="listo", success=True)

    turn = _Turn(finishes)
    assert await asyncio.wait_for(turn.start(), timeout=1) == "Resumen"
    assert turn.tool_results == ["listo"]


async def test_tool_that_ignores_the_cancel_does_not_hold_the_turn(monkeypatch):
    monkeypatch.setattr(_tool_loop, "_INTERRUPT_GRACE_SECONDS", 0.02)
    release = asyncio.Event()

    async def stubborn() -> ToolResult:
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                continue
        return ToolResult(tool_name="slow", output="tarde", success=True)

    turn = _Turn(stubborn)
    task = turn.start()
    await turn.stop()

    assert await asyncio.wait_for(task, timeout=1) == "Resumen"
    assert turn.tool_results == [_INTERRUPTED_TOOL_RESULT]
    release.set()


async def test_without_stop_an_interruptible_tool_runs_as_always():
    async def quick() -> ToolResult:
        return ToolResult(tool_name="slow", output="ok", success=True)

    turn = _Turn(quick)
    assert await asyncio.wait_for(turn.start(), timeout=1) == "Resumen"
    assert turn.tool_results == ["ok"]


async def test_cancelling_the_whole_turn_still_cancels_the_tool():
    """El apagado del daemon cancela la task del turno: la tool no puede quedar huérfana."""
    cleaned = asyncio.Event()

    async def slow() -> ToolResult:
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            cleaned.set()
        raise AssertionError("inalcanzable")

    turn = _Turn(slow)
    task = turn.start()
    await asyncio.wait_for(turn.running.wait(), timeout=1)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert cleaned.is_set()


async def test_tool_cancelled_on_its_own_is_not_reported_as_a_stop():
    async def cancels_itself() -> ToolResult:
        raise asyncio.CancelledError

    turn = _Turn(cancels_itself)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(turn.start(), timeout=1)
    assert turn.tool_results == []


@pytest.mark.parametrize("interruptible", [True, False])
async def test_stop_while_the_channel_is_told_does_not_start_the_tool(interruptible):
    """El /stop llega entre el chequeo del batch y la ejecución (aviso ``tool_started``)."""
    turn: _Turn

    async def tool() -> ToolResult:
        raise AssertionError("no debía arrancar")

    turn = _Turn(tool, interruptible=interruptible)

    async def told(_name: str) -> None:
        await turn.registry.request_cancel(_SCOPE)

    turn.sink.tool_started = told
    assert await asyncio.wait_for(turn.start(), timeout=1) == "Resumen"
    assert turn.executed == []
    assert turn.tool_results == [_CANCELLED_TOOL_RESULT]


@pytest.mark.parametrize("wrapped", [True, False])
async def test_failure_while_cleaning_up_is_still_an_interruption(wrapped):
    """El executor real convierte la excepción en un resultado fallido; otro puede lanzarla."""

    async def fails_to_clean() -> ToolResult:
        try:
            await asyncio.Event().wait()
        finally:
            if wrapped:
                return ToolResult(tool_name="slow", output="Error interno", success=False)  # noqa: B012
            raise RuntimeError("limpieza")

    turn = _Turn(fails_to_clean)
    task = turn.start()
    await turn.stop()

    assert await asyncio.wait_for(task, timeout=1) == "Resumen"
    assert turn.tool_results == [_INTERRUPTED_TOOL_RESULT]


async def test_cancelling_the_turn_during_the_grace_does_not_cut_the_cleanup():
    cleaning = asyncio.Event()
    cleaned = asyncio.Event()

    async def slow() -> ToolResult:
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await asyncio.sleep(0.02)
            cleaned.set()
        raise AssertionError("inalcanzable")

    turn = _Turn(slow)
    task = turn.start()
    await turn.stop()
    await asyncio.wait_for(cleaning.wait(), timeout=1)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=1)
    assert cleaned.is_set()


async def test_cancelling_the_turn_does_not_wait_forever_for_a_stubborn_tool(monkeypatch):
    monkeypatch.setattr(_tool_loop, "_INTERRUPT_GRACE_SECONDS", 0.02)
    release = asyncio.Event()

    async def stubborn() -> ToolResult:
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                continue
        return ToolResult(tool_name="slow", output="tarde", success=True)

    turn = _Turn(stubborn)
    task = turn.start()
    await asyncio.wait_for(turn.running.wait(), timeout=1)
    task.cancel()

    done, _ = await asyncio.wait({task}, timeout=1)
    release.set()
    assert done and task.cancelled()
