"""Reanudar una delegación cortada por tiempo o por iteraciones, con tope y corte por no avanzar.

Cadena REAL (tool → cola → one-shot → SQLite); solo el LLM del hijo y el padre están guionados.
Ver ``reanudar-delegacion-cortada`` en ``docs/migraciones.md``.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from inaki.agents.delegation.background_tasks_tool import BackgroundTasksTool
from inaki.agents.delegation.delegate_tool import DelegateTool
from inaki.agents.delegation.sqlite_task_store import SQLiteBackgroundTaskStore
from inaki.kernel._tool_loop import run_tool_loop
from inaki.kernel.domain.background_task import RESUME_LIMIT
from inaki.kernel.domain.inflight import InflightQueue
from inaki.kernel.domain.llm_response import LLMResponse
from inaki.kernel.ports.tool_port import ToolResult
from inaki.shared.message import Message, MessageOrigin, Role
from inaki.tools.registry import ToolRegistry
from tests.agents.test_background_delegation_e2e import (
    _HUGE_OUTPUT,
    Setup,
    ScriptedLLM,
    _closing,
    _delegate,
    _go_to_tool,
    _pause,
    _row,
    _setup,
    _until_finished,
    _until_notified,
)


class FailingLLM(ScriptedLLM):
    """Como ``ScriptedLLM``, pero una respuesta que es una excepción se lanza."""

    def __init__(self, *answers: LLMResponse | Exception) -> None:
        super().__init__(*answers)  # type: ignore[arg-type]

    async def complete(self, messages, system_prompt, tools=None):  # noqa: ANN001
        answer = await super().complete(messages, system_prompt, tools)
        if isinstance(answer, Exception):
            raise answer
        return answer


async def _resume(m: Setup, task_id: str, task: str = "Seguí.", **kwargs) -> dict:
    result = await m.tool.execute(resume=task_id, task=task, **kwargs)
    return json.loads(result.output)


async def _run_and_fail(m: Setup) -> str:
    task_id = await _delegate(m)
    await m.parent.arrived(1)
    await _until_finished(m)
    return task_id


def _success() -> LLMResponse:
    return _closing("success", "Listo.")


# --- qué se puede reanudar ---------------------------------------------------------


async def test_out_of_iterations_resumes_with_full_history_and_full_budget(tmp_path: Path) -> None:
    llm = FailingLLM(
        _go_to_tool("c1"),
        _go_to_tool("c2"),
        _closing("success", "a medias"),  # informe de cierre al agotar las 2 iteraciones
        _go_to_tool("c3"),
        _success(),
    )
    m = _setup(tmp_path / "bg.db", llm, max_iterations=2)
    await m.queue.start()
    try:
        task_id = await _run_and_fail(m)
        failed = await _row(m, task_id)
        result = await _resume(m, task_id, "Terminá lo que falta.")
        await m.parent.arrived(2)
        await _until_finished(m)
        final = await _row(m, task_id)
    finally:
        await m.queue.stop()

    assert failed.status == "delivered" and failed.failure is not None
    assert failed.failure.kind == "max_iterations"
    assert f'delegate(resume="{task_id}"' in m.parent.prompts[0]
    assert result["status"] == "success", result
    assert "2 iterations" in result["details"]
    seen = llm.calls[3]
    assert [s.role for s in seen] == [
        Role.USER, Role.ASSISTANT, Role.TOOL, Role.ASSISTANT, Role.TOOL, Role.ASSISTANT, Role.USER,
    ]  # fmt: skip
    assert seen[2].content == _HUGE_OUTPUT  # entero, no recortado al tope por mensaje
    assert "Terminá lo que falta." in seen[-1].content
    assert final.status == "delivered" and final.resume_count == 1
    assert m.parent.prompts[1].startswith(f"[{task_id}] success")
    assert f"Resumed 1 of {RESUME_LIMIT}" in m.parent.prompts[1]
    assert "Resumed" not in m.parent.prompts[0]


async def test_timeout_with_a_tool_in_flight_closes_the_pair_as_unknown(tmp_path: Path) -> None:
    llm = FailingLLM(_go_to_tool("c1"), _success())
    m = _setup(tmp_path / "bg.db", llm)
    m.executor.execute = AsyncMock(side_effect=TimeoutError())
    await m.queue.start()
    try:
        task_id = await _run_and_fail(m)
        result = await _resume(m, task_id)
        await m.parent.arrived(2)
        await _until_finished(m)
    finally:
        await m.queue.stop()

    assert result["status"] == "success", result
    seen = llm.calls[1]
    assert seen[2].role is Role.TOOL and seen[2].tool_call_id == "c1"
    assert "unknown" in seen[2].content and "side effects" in seen[2].content
    assert seen[3].role is Role.USER and "ran out of time" in seen[3].content


async def test_real_timeout_is_resumable(tmp_path: Path) -> None:
    llm = FailingLLM(_go_to_tool("c1"), _success())
    m = _setup(tmp_path / "bg.db", llm)
    m.tool._timeout_seconds = 1

    async def hang(*_args, **_kwargs):
        await asyncio.sleep(30)

    m.executor.execute = AsyncMock(side_effect=hang)
    await m.queue.start()
    try:
        task_id = await _run_and_fail(m)
        failed = await _row(m, task_id)
        result = await _resume(m, task_id)
        await m.parent.arrived(2)
        await _until_finished(m)
    finally:
        await m.queue.stop()

    assert failed.failure is not None and failed.failure.kind == "timeout"
    assert result["status"] == "success", result


async def test_survives_a_restart(tmp_path: Path) -> None:
    db = tmp_path / "bg.db"
    first = _setup(db, FailingLLM(_go_to_tool("c1"), TimeoutError()))
    await first.queue.start()
    try:
        task_id = await _run_and_fail(first)
    finally:
        await first.queue.stop()

    second = _setup(db, FailingLLM(_success()))
    await second.queue.start()
    try:
        result = await _resume(second, task_id)
        await second.parent.arrived(1)
        await _until_finished(second)
    finally:
        await second.queue.stop()

    assert result["status"] == "success", result
    assert second.parent.prompts[0].startswith(f"[{task_id}] success")


async def test_an_error_of_the_child_is_not_resumable(tmp_path: Path) -> None:
    m = _setup(tmp_path / "bg.db", FailingLLM(_go_to_tool("c1"), RuntimeError("boom")))
    await m.queue.start()
    try:
        task_id = await _run_and_fail(m)
        result = await _resume(m, task_id)
    finally:
        await m.queue.stop()

    assert result["reason"] == "not_awaiting"
    assert "delegate(resume" not in m.parent.prompts[0]


async def test_a_successful_task_is_not_resumable(tmp_path: Path) -> None:
    m = _setup(tmp_path / "bg.db", FailingLLM(_success()))
    await m.queue.start()
    try:
        task_id = await _run_and_fail(m)
        result = await _resume(m, task_id)
    finally:
        await m.queue.stop()

    assert result["reason"] == "not_awaiting"


@pytest.mark.parametrize("max_concurrent", [1, 2])
async def test_parent_resumes_inside_the_delivery_of_the_failure(
    tmp_path: Path, max_concurrent: int
) -> None:
    """El caso normal: el padre reanuda en el turno que procesa el ``[bg-N] failed``. Ese tramo
    viejo, al terminar su entrega, no puede pisar el estado del nuevo."""
    m = _setup(tmp_path / "bg.db", FailingLLM(_go_to_tool("c1"), TimeoutError(), _success()))
    m.queue._semaphore = asyncio.Semaphore(max_concurrent)
    answers: list[dict] = []
    original = m.parent.dispatch

    async def dispatch(**kw) -> str:
        response = await original(**kw)
        if len(m.parent.calls) == 1:
            answers.append(await _resume(m, kw["prompt"].split("]")[0][1:]))
            await asyncio.sleep(0.1)  # con dos slots, el tramo 2 termina antes que este turno
        return response

    m.parent.dispatch = dispatch  # type: ignore[method-assign]
    await m.queue.start()
    try:
        task_id = await _delegate(m)
        await m.parent.arrived(2)
        await _until_finished(m)
        await asyncio.sleep(0.15)
        final = await _row(m, task_id)
    finally:
        await m.queue.stop()

    assert answers[0]["status"] == "success", answers
    assert final.status == "delivered" and final.result_status == "success"
    assert final.failure is None and final.resume_count == 1
    assert len(m.parent.calls) == 2


async def test_a_turn_that_resumed_and_then_failed_is_not_repeated(tmp_path: Path) -> None:
    m = _setup(tmp_path / "bg.db", FailingLLM(_go_to_tool("c1"), TimeoutError(), _success()))
    original = m.parent.dispatch

    async def dispatch(**kw) -> str:
        response = await original(**kw)
        if len(m.parent.calls) == 1:
            await _resume(m, kw["prompt"].split("]")[0][1:])
            raise RuntimeError("se cayó el proveedor")
        return response

    m.parent.dispatch = dispatch  # type: ignore[method-assign]
    await m.queue.start()
    try:
        await _delegate(m)
        await m.parent.arrived(2)
        await _until_finished(m)
        await asyncio.sleep(0.8)  # el reintento llegaría a los 0.5
    finally:
        await m.queue.stop()

    assert ["failed" in p.split("\n")[0] for p in m.parent.prompts] == [True, False]


async def test_two_simultaneous_resumes_only_one_wins(tmp_path: Path) -> None:
    m = _setup(tmp_path / "bg.db", FailingLLM(_go_to_tool("c1"), TimeoutError(), _success()))
    await m.queue.start()
    try:
        task_id = await _run_and_fail(m)
        results = await asyncio.gather(_resume(m, task_id), _resume(m, task_id))
        await m.parent.arrived(2)
        await _until_finished(m)
        final = await _row(m, task_id)
    finally:
        await m.queue.stop()

    assert sorted(r["status"] for r in results) == ["failed", "success"]
    assert final.resume_count == 1


async def test_another_agent_cannot_resume_it(tmp_path: Path) -> None:
    m = _setup(tmp_path / "bg.db", FailingLLM(_go_to_tool("c1"), TimeoutError()))
    await m.queue.start()
    try:
        task_id = await _run_and_fail(m)
        outcome = await m.queue.resume(task_id, "otro", "Seguí.")
    finally:
        await m.queue.stop()

    assert outcome.outcome == "not_found"


# --- presupuesto -------------------------------------------------------------------


async def test_a_question_on_the_last_iteration_still_pauses(tmp_path: Path) -> None:
    """Cada reanudación trae el presupuesto completo: no hace falta que sobre nada."""
    m = _setup(
        tmp_path / "bg.db",
        FailingLLM(_go_to_tool("c1"), _pause(), _go_to_tool("c2"), _success()),
        max_iterations=2,
    )
    await m.queue.start()
    try:
        task_id = await _delegate(m)
        await m.parent.arrived(1)
        await _until_notified(m, task_id)
        result = await _resume(m, task_id, "La B.")
        await m.parent.arrived(2)
        await _until_finished(m)
        final = await _row(m, task_id)
    finally:
        await m.queue.stop()

    assert result["status"] == "success", result
    assert final.result_status == "success" and final.iterations_used == 4


# --- tope y corte por no avanzar ----------------------------------------------------


async def test_the_limit_stops_it_and_force_resume_passes(tmp_path: Path) -> None:
    llm = FailingLLM(_go_to_tool("c1"), TimeoutError(), _go_to_tool("c2"), TimeoutError())
    m = _setup(tmp_path / "bg.db", llm)
    await m.queue.start()
    try:
        task_id = await _run_and_fail(m)
        await m.store.update(task_id, resume_count=RESUME_LIMIT)
        rejected = await _resume(m, task_id)
        untouched = await _row(m, task_id)
        forced = await _resume(m, task_id, force_resume=True)
        await m.parent.arrived(2)
        await _until_finished(m)
        final = await _row(m, task_id)
    finally:
        await m.queue.stop()

    assert rejected["reason"] == "resume_limit_reached"
    assert "force_resume" in rejected["summary"] and "user" in rejected["summary"]
    assert untouched.status == "delivered" and untouched.failure is not None
    assert forced["status"] == "success", forced
    assert final.resume_count == RESUME_LIMIT + 1 and final.forced_resumes == 1
    assert "force_resume" in m.parent.prompts[1]  # el aviso dice qué hace falta para seguir


async def test_two_resumes_without_progress_stop_it(tmp_path: Path) -> None:
    llm = FailingLLM(_go_to_tool("c1"), *[TimeoutError() for _ in range(3)], _success())
    m = _setup(tmp_path / "bg.db", llm)
    await m.queue.start()
    try:
        task_id = await _run_and_fail(m)
        for n in (2, 3):
            assert (await _resume(m, task_id))["status"] == "success"
            await m.parent.arrived(n)
            await _until_finished(m)
        rejected = await _resume(m, task_id)
        forced = await _resume(m, task_id, force_resume=True)
        await m.parent.arrived(4)
        await _until_finished(m)
        final = await _row(m, task_id)
    finally:
        await m.queue.stop()

    assert rejected["reason"] == "no_progress"
    assert "force_resume" in m.parent.prompts[2]
    assert forced["status"] == "success"
    assert final.stalled_resumes == 0 and final.forced_resumes == 1


async def test_progress_resets_the_stall_count(tmp_path: Path) -> None:
    llm = FailingLLM(
        _go_to_tool("c1"), TimeoutError(),
        TimeoutError(),
        _go_to_tool("c2"), TimeoutError(),
        TimeoutError(),
        _success(),
    )  # fmt: skip
    m = _setup(tmp_path / "bg.db", llm)
    await m.queue.start()
    try:
        task_id = await _run_and_fail(m)
        for n in (2, 3, 4, 5):
            assert (await _resume(m, task_id))["status"] == "success"
            await m.parent.arrived(n)
            await _until_finished(m)
        final = await _row(m, task_id)
    finally:
        await m.queue.stop()

    assert final.result_status == "success"


async def test_force_resume_that_was_not_needed_is_not_recorded_as_forced(tmp_path: Path) -> None:
    m = _setup(tmp_path / "bg.db", FailingLLM(_go_to_tool("c1"), TimeoutError(), _success()))
    await m.queue.start()
    try:
        task_id = await _run_and_fail(m)
        await _resume(m, task_id, force_resume=True)
        await m.parent.arrived(2)
        await _until_finished(m)
        final = await _row(m, task_id)
    finally:
        await m.queue.stop()

    assert final.resume_count == 1 and final.forced_resumes == 0


async def test_a_paused_question_at_the_limit_says_it_needs_the_user(tmp_path: Path) -> None:
    m = _setup(tmp_path / "bg.db", FailingLLM(_pause(), _pause("¿Y el monto?")))
    await m.queue.start()
    try:
        task_id = await _delegate(m)
        await m.parent.arrived(1)
        await _until_notified(m, task_id)
        m.queue._tasks[task_id].resume_count = RESUME_LIMIT - 1
        assert (await _resume(m, task_id, "La B."))["status"] == "success"
        await m.parent.arrived(2)
        await _until_notified(m, task_id)
        rejected = await _resume(m, task_id, "500")
        row = await _row(m, task_id)
    finally:
        await m.queue.stop()

    assert "force_resume" in m.parent.prompts[1]
    assert rejected["reason"] == "resume_limit_reached"
    assert row.status == "awaiting_input"  # el rechazo no la toca


async def test_inspect_shows_how_it_was_resumed(tmp_path: Path) -> None:
    m = _setup(tmp_path / "bg.db", FailingLLM(_go_to_tool("c1"), TimeoutError()))
    await m.queue.start()
    try:
        task_id = await _run_and_fail(m)
        tool = BackgroundTasksTool(queue=m.queue, caller_agent_id="inaki")
        payload = json.loads((await tool.execute(action="inspect", task_id=task_id)).output)
    finally:
        await m.queue.stop()

    assert payload["resumes"] == {
        "count": 0, "limit": RESUME_LIMIT, "forced": 0, "without_progress": 0,
    }  # fmt: skip
    assert payload["resumable"] is True
    assert f'delegate(resume="{task_id}"' in payload["how_to_resume"]


# --- una base anterior --------------------------------------------------------------


async def test_old_db_gains_the_columns_and_its_failures_are_not_resumable(tmp_path: Path) -> None:
    """Un fallo anterior no guardó su historial completo: no se promete continuarlo."""
    db = tmp_path / "bg.db"
    m = _setup(db, FailingLLM(_go_to_tool("c1"), TimeoutError()))
    await m.queue.start()
    try:
        task_id = await _run_and_fail(m)
    finally:
        await m.queue.stop()
    with sqlite3.connect(db) as conn:
        for column in ("resume_count", "forced_resumes", "stalled_resumes"):
            conn.execute(f"ALTER TABLE bg_tasks DROP COLUMN {column}")
        old = json.loads(conn.execute("SELECT failure_json FROM bg_tasks").fetchone()[0])
        old.pop("resumable")
        conn.execute("UPDATE bg_tasks SET failure_json = ?", (json.dumps(old),))

    again = _setup(db, FailingLLM())
    await again.queue.start()
    try:
        row = await _row(again, task_id)
        result = await _resume(again, task_id)
    finally:
        await again.queue.stop()

    assert (row.resume_count, row.forced_resumes, row.stalled_resumes) == (0, 0, 0)
    assert result["reason"] == "not_awaiting"


async def test_snapshot_waits_for_writes_in_flight(tmp_path: Path) -> None:
    """Un timeout corta al hijo en el ``await`` del INSERT: la foto no puede adelantarse."""
    store = SQLiteBackgroundTaskStore(tmp_path / "bg.db")
    m = _setup(tmp_path / "seed.db", FailingLLM(TimeoutError()))
    await m.queue.start()
    task_id = await _run_and_fail(m)
    seed = await _row(m, task_id)
    await m.queue.stop()
    await store.open()
    try:
        task_id = await store.create(seed)
        recorder = store.transcript(task_id)
        message = Message(role=Role.USER, content="hola")
        recorder.trace.append(message)
        writing = asyncio.create_task(recorder.record(message))
        await asyncio.sleep(0)
        writing.cancel()
        await store.full_snapshot(task_id, recorder.trace, from_seq=0)
    finally:
        await store.close()


# --- quién puede forzar --------------------------------------------------------------


def _registry_with_delegate() -> tuple[ToolRegistry, AsyncMock]:
    tool = DelegateTool(
        allowed_targets=[],
        max_iterations_per_sub=5,
        timeout_seconds=5,
        caller_agent_id="inaki",
        caller_container=MagicMock(),
        queue=MagicMock(),
    )
    tool.execute = AsyncMock(  # type: ignore[method-assign]
        return_value=ToolResult(tool_name="delegate", output="ok", success=True)
    )
    registry = ToolRegistry(AsyncMock())
    registry.register(tool)
    return registry, tool.execute


@pytest.mark.parametrize("force", [True, "true", "True "])
async def test_only_the_operator_can_force(force: object) -> None:
    registry, execute = _registry_with_delegate()
    args = {"resume": "bg-1000", "task": "x", "force_resume": force}

    rejected = await registry.execute("delegate", args, operator=False)
    allowed = await registry.execute("delegate", args, operator=True)

    assert not rejected.success and "force_resume" in rejected.output
    assert allowed.success
    assert execute.await_count == 1


@pytest.mark.parametrize("extra", [{}, {"force_resume": False}, {"force_resume": "false"}])
async def test_resuming_without_force_needs_no_operator(extra: dict) -> None:
    registry, _ = _registry_with_delegate()
    result = await registry.execute(
        "delegate", {"resume": "bg-1000", "task": "x", **extra}, operator=False
    )
    assert result.success


def _force_call(call_id: str) -> dict:
    args = json.dumps({"resume": "bg-1000", "task": "x", "force_resume": True})
    return {"id": call_id, "function": {"name": "delegate", "arguments": args}}


async def _loop(answers: list[LLMResponse], *, operator: bool, **kwargs) -> tuple[list, AsyncMock]:
    registry, execute = _registry_with_delegate()
    trace: list[Message] = []
    await run_tool_loop(
        llm=ScriptedLLM(*answers),
        tools=registry,
        messages=[Message(role=Role.USER, content="reanudala")],
        system_prompt="p",
        tool_schemas=[],
        max_iterations=10,
        circuit_breaker_threshold=99,
        agent_id="inaki",
        tool_trace=trace,
        operator_turn=operator,
        **kwargs,
    )
    return [m for m in trace if m.role is Role.TOOL], execute


async def test_one_user_message_allows_one_forced_resume() -> None:
    answers = [
        LLMResponse(text_blocks=[], tool_calls=[_force_call("a"), _force_call("b")]),
        LLMResponse.of_text("fin"),
    ]
    results, execute = await _loop(answers, operator=True)

    assert execute.await_count == 1
    assert results[0].tool_ok is True and results[1].tool_ok is False
    assert "mensaje" in results[1].content


async def test_a_background_turn_cannot_force() -> None:
    answers = [
        LLMResponse(text_blocks=[], tool_calls=[_force_call("a")]),
        LLMResponse.of_text("fin"),
    ]
    results, execute = await _loop(answers, operator=False)

    assert execute.await_count == 0
    assert results[0].tool_ok is False


@pytest.mark.parametrize(
    ("origin", "expected"), [(None, 2), (MessageOrigin.BACKGROUND, 1), (MessageOrigin.SCHEDULER, 1)]
)
async def test_another_message_of_the_user_allows_another(
    origin: MessageOrigin | None, expected: int
) -> None:
    """Solo cuenta lo que escribió la persona: un ``[bg-N]`` que entra a mitad de turno, no."""
    inflight = InflightQueue()

    class _Llm(ScriptedLLM):
        async def complete(self, messages, system_prompt, tools=None):  # noqa: ANN001
            if not self.calls:
                inflight.enqueue(Message(role=Role.USER, content="otra", origin=origin))
            return await super().complete(messages, system_prompt, tools)

    registry, execute = _registry_with_delegate()
    await run_tool_loop(
        llm=_Llm(
            LLMResponse(text_blocks=[], tool_calls=[_force_call("a")]),
            LLMResponse(text_blocks=[], tool_calls=[_force_call("b")]),
            LLMResponse.of_text("fin"),
        ),
        tools=registry,
        messages=[Message(role=Role.USER, content="reanudala")],
        system_prompt="p",
        tool_schemas=[],
        max_iterations=10,
        circuit_breaker_threshold=99,
        agent_id="inaki",
        operator_turn=True,
        inflight=inflight,
    )
    assert execute.await_count == expected


async def test_a_forced_resume_that_failed_does_not_spend_the_message() -> None:
    registry, execute = _registry_with_delegate()
    execute.side_effect = [
        ToolResult(tool_name="delegate", output="no", success=False, retryable=True),
        ToolResult(tool_name="delegate", output="ok", success=True),
    ]
    await run_tool_loop(
        llm=ScriptedLLM(
            LLMResponse(text_blocks=[], tool_calls=[_force_call("a")]),
            LLMResponse(text_blocks=[], tool_calls=[_force_call("b")]),
            LLMResponse.of_text("fin"),
        ),
        tools=registry,
        messages=[Message(role=Role.USER, content="reanudala")],
        system_prompt="p",
        tool_schemas=[],
        max_iterations=10,
        circuit_breaker_threshold=99,
        agent_id="inaki",
        operator_turn=True,
    )
    assert execute.await_count == 2
