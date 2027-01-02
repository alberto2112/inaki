"""El sandbox de una delegación: workdir propio siempre, y el workspace del padre solo si lo presta.

Cubre ``odd/tasks/delegation-workdir.md``: las tools de ficheros del hijo encerradas en su
directorio, ``delegate(grant_parent_workspace=...)``, su persistencia y su reanudación.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from inaki.agents.delegation.background_queue import BackgroundDelegationQueueAdapter
from inaki.agents.delegation.background_tasks_tool import BackgroundTasksTool
from inaki.agents.delegation.delegate_tool import DelegateTool
from inaki.agents.delegation.sqlite_task_store import SQLiteBackgroundTaskStore
from inaki.agents.delegation.workdirs import WorkdirManager
from inaki.app.assembly import child_resolver
from inaki.config import AgentDelegationConfig, WorkspaceConfig
from inaki.kernel.domain.background_task import (
    BackgroundTask,
    ChildReach,
    EnqueuedTask,
    ResumeOutcome,
    WorkdirUnavailable,
)
from inaki.kernel.domain.llm_response import LLMResponse
from inaki.kernel.ports.tool_port import ITool, ToolResult
from inaki.kernel.ports.turn_tracer_port import NullTurnTracer
from inaki.shared.message import Message, Role
from inaki.tools.registry import ToolRegistry
from inaki.tools.wiring import build_builtin_tools, build_child_file_tools
from tests.app.conftest import FakeRegistry, agent_cfg

_NEEDS_INPUT = '```json\n{"status": "needs_input", "summary": "x", "question": "¿Cuál?"}\n```'
_OK = '```json\n{"status": "success", "summary": "listo"}\n```'


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    root = (tmp_path / "ws").resolve()
    (root / "dwss" / "aaaaaaaa").mkdir(parents=True)
    (root / "padre.txt").write_text("del padre", encoding="utf-8")
    (tmp_path / "fuera.txt").write_text("fuera", encoding="utf-8")
    return root


def _cfg(ws: Path, containment: str = "strict"):
    return agent_cfg(
        "ana",
        workspace=WorkspaceConfig(path=str(ws), containment=containment),  # type: ignore[arg-type]
        delegation=AgentDelegationConfig(enabled=True),
    )


def _child_tools(ws: Path, *, grant: bool, containment: str = "strict") -> dict[str, ITool]:
    reach = ChildReach(workdir=str(ws / "dwss" / "aaaaaaaa"), parent_workspace=grant)
    return {t.name: t for t in build_child_file_tools(_cfg(ws, containment), reach)}


async def _call_all(tools: dict[str, ITool], path: str) -> dict[str, ToolResult]:
    """Las cuatro file tools sobre ``path``. El fichero existe y dice algo con 'd'."""
    return {
        "read_file": await tools["read_file"].execute(file_path=path),
        "edit_file": await tools["edit_file"].execute(
            file_path=path, edits=[{"op": "replace", "pattern": "d", "replacement": "D"}]
        ),
        "patch_file": await tools["patch_file"].execute(
            file_path=path, patches=[{"start_line": 1, "end_line": 1, "content": "P"}]
        ),
        "write_file": await tools["write_file"].execute(
            file_path=path, content="W", mode="overwrite"
        ),
    }


# --- las tools del hijo -----------------------------------------------------------------------


@pytest.mark.parametrize("grant", [False, True])
async def test_relative_paths_start_in_the_workdir(ws: Path, grant: bool) -> None:
    tools = _child_tools(ws, grant=grant)

    written = await tools["write_file"].execute(file_path="informe.md", content="hola")
    read = await tools["read_file"].execute(file_path="informe.md")

    assert written.success and read.success
    assert (ws / "dwss" / "aaaaaaaa" / "informe.md").read_text(encoding="utf-8") == "hola"
    assert not (ws / "informe.md").exists()


@pytest.mark.parametrize("containment", ["strict", "warn", "off"])
@pytest.mark.parametrize("kind", ["absolute", "dotdot", "symlink"])
async def test_without_grant_every_file_tool_stays_in_the_workdir(
    ws: Path, containment: str, kind: str
) -> None:
    """La contención del padre no afloja la del hijo."""
    (ws / "dwss" / "aaaaaaaa" / "enlace.txt").symlink_to(ws / "padre.txt")
    path = {
        "absolute": str(ws / "padre.txt"),
        "dotdot": "../../padre.txt",
        "symlink": "enlace.txt",
    }[kind]

    results = await _call_all(_child_tools(ws, grant=False, containment=containment), path)

    assert {name: r.success for name, r in results.items()} == dict.fromkeys(results, False)
    assert (ws / "padre.txt").read_text(encoding="utf-8") == "del padre"
    for result in results.values():
        # Accionable: qué le falta y qué hacer, en vez de probar otras rutas.
        assert "workspace of the agent that delegated" in result.output
        assert "needs_input" in result.output


async def test_with_grant_every_file_tool_reaches_the_parent_workspace(ws: Path) -> None:
    results = await _call_all(_child_tools(ws, grant=True), str(ws / "padre.txt"))

    assert {name: r.success for name, r in results.items()} == dict.fromkeys(results, True)
    assert (ws / "padre.txt").read_text(encoding="utf-8") == "W"


@pytest.mark.parametrize(
    ("containment", "reaches"), [("strict", False), ("warn", True), ("off", True)]
)
async def test_with_grant_the_ceiling_is_the_parent_reach(
    ws: Path, containment: str, reaches: bool
) -> None:
    outside = str(ws.parent / "fuera.txt")
    child = _child_tools(ws, grant=True, containment=containment)
    parent = {t.name: t for t in build_builtin_tools(_cfg(ws, containment), workspace=ws)}

    from_child = await child["read_file"].execute(file_path=outside)
    from_parent = await parent["read_file"].execute(file_path=outside)

    assert from_child.success is reaches
    assert from_parent.success is reaches


async def test_with_grant_a_workdir_outside_the_current_workspace_still_works(
    ws: Path, tmp_path: Path
) -> None:
    """El operador movió ``workspace.path`` con una tarea pausada: su directorio sigue siendo suyo."""
    old = tmp_path / "viejo" / "dwss" / "bbbbbbbb"
    old.mkdir(parents=True)
    reach = ChildReach(workdir=str(old), parent_workspace=True)
    tools = {t.name: t for t in build_child_file_tools(_cfg(ws), reach)}

    assert (await tools["write_file"].execute(file_path="a.txt", content="x")).success
    assert (await tools["read_file"].execute(file_path=str(ws / "padre.txt"))).success


# --- el registro del hijo ---------------------------------------------------------------------


class _Ping(ITool):
    name = "ping"
    description = "ping"
    parameters_schema = {"type": "object", "properties": {}}
    aliases = frozenset({"pong"})
    requires_operator = True

    async def execute(self, **kwargs) -> ToolResult:
        return ToolResult(tool_name=self.name, output="pong", success=True)


def _parent_registry(ws: Path) -> ToolRegistry:
    registry = ToolRegistry(embedder=AsyncMock())
    for tool in build_builtin_tools(_cfg(ws), workspace=ws):
        registry.register(tool)
    registry.register(_Ping())
    return registry


async def test_child_view_swaps_file_tools_and_keeps_everything_else(ws: Path) -> None:
    parent = _parent_registry(ws)
    child = parent.with_replaced(_child_tools(ws, grant=False).values())

    blocked = await child.execute("read_file", {"file_path": str(ws / "padre.txt")}, operator=False)
    still_parent = await parent.execute("read_file", {"file_path": "padre.txt"}, operator=False)

    assert blocked.success is False
    assert still_parent.success is True
    assert child.get_schemas() == parent.get_schemas()
    assert child.resolve_name("pong") == "ping"
    assert child.requires_operator("ping", {}) is True
    assert (await child.execute("ping", {}, operator=False)).success is False


async def test_child_view_sees_the_turn_tools(ws: Path) -> None:
    parent = _parent_registry(ws)
    extra = _Ping()
    extra.name = "del_turno"  # type: ignore[misc]
    extra.aliases = frozenset()  # type: ignore[misc]
    parent.add_turn_source(SimpleNamespace(turn_tools=AsyncMock(return_value=[extra])))  # type: ignore[arg-type]
    child = parent.with_replaced([])

    async with child.open_turn():
        names = [s["function"]["name"] for s in child.get_schemas()]

    assert "del_turno" in names


async def test_child_view_does_not_touch_an_extension_that_took_the_name(ws: Path) -> None:
    """Una extensión que pisó ``read_file`` conserva su privilegio: no se cambia por el builtin."""
    parent = _parent_registry(ws)
    own = _Ping()
    own.name = "read_file"  # type: ignore[misc]
    own.aliases = frozenset()  # type: ignore[misc]
    parent.register(own)

    child = parent.with_replaced(_child_tools(ws, grant=False).values())

    assert child.requires_operator("read_file", {}) is True


# --- el hijo que arma el composition root -----------------------------------------------------


def _resolver(ws: Path):
    parent = _cfg(ws)
    registry = FakeRegistry(
        [parent], [agent_cfg("r")], raw={"r": {"id": "r", "name": "R", "description": "R"}}
    )
    caller = SimpleNamespace(
        agent_config=parent, llm=MagicMock(), tools=_parent_registry(ws), tracer=NullTurnTracer()
    )
    return child_resolver(registry, {"ana": caller}), caller  # type: ignore[arg-type, dict-item]


async def test_two_children_of_the_same_parent_do_not_share_reach(ws: Path) -> None:
    resolve, caller = _resolver(ws)
    workdir = str(ws / "dwss" / "aaaaaaaa")
    args = {"file_path": str(ws / "padre.txt")}

    closed = resolve("ana", "r", ChildReach(workdir=workdir, parent_workspace=False))
    opened = resolve("ana", "r", ChildReach(workdir=workdir, parent_workspace=True))
    assert closed is not None and opened is not None
    results = await asyncio.gather(
        closed._tools.execute("read_file", args, operator=False),
        opened._tools.execute("read_file", args, operator=False),
        caller.tools.execute("read_file", args, operator=False),
    )

    assert [r.success for r in results] == [False, True, True]


# --- la cola ----------------------------------------------------------------------------------


class _Child:
    """Hijo de mentira: devuelve ``answers`` en orden y guarda con qué tarea lo llamaron."""

    system_prompt = "Sos el hijo."

    def __init__(self, *answers: str) -> None:
        self.answers = list(answers)
        self.tasks: list[str] = []

    async def execute(self, *, task: str, recorder=None, **_: object) -> str:
        self.tasks.append(task)
        answer = self.answers.pop(0)
        for message in (
            Message(role=Role.USER, content=task),
            Message(role=Role.ASSISTANT, content=answer),
        ):
            recorder.trace.append(message)
            await recorder.record(message)
        return answer


def _queue(ws: Path, tmp_path: Path, child: _Child):
    reaches: list[ChildReach | None] = []

    def resolve(_caller: str, _target: str, reach: ChildReach | None):
        reaches.append(reach)
        return child

    store = SQLiteBackgroundTaskStore(tmp_path / "bg.db")
    queue = BackgroundDelegationQueueAdapter(
        dispatcher=MagicMock(dispatch=AsyncMock(return_value="")),
        one_shot_resolver=resolve,  # type: ignore[arg-type]
        store=store,
        workdirs=WorkdirManager({"ana": ws}),
    )
    return queue, store, reaches


async def _enqueue(queue, **extra) -> EnqueuedTask:
    return await queue.enqueue(
        caller_agent_id="ana",
        target_agent_id="r",
        prompt="hacé X",
        system_prompt=None,
        channel="telegram",
        chat_id="1",
        max_iterations=5,
        timeout_seconds=30,
        **extra,
    )


async def _until(store, task_id: str, status: str) -> BackgroundTask:
    for _ in range(300):
        row = await store.get(task_id, "ana")
        if row is not None and row.status == status:
            return row
        await asyncio.sleep(0.01)
    raise AssertionError(f"{task_id} no llegó a {status}: {row}")


@pytest.mark.parametrize("grant", [False, True])
async def test_every_delegation_gets_a_workdir_and_its_reach(
    ws: Path, tmp_path: Path, grant: bool
) -> None:
    child = _Child(_OK)
    queue, store, reaches = _queue(ws, tmp_path, child)
    await queue.start()
    try:
        enqueued = await _enqueue(queue, grant_parent_workspace=grant)
        row = await _until(store, enqueued.task_id, "delivered")
        inspection = await queue.inspect(enqueued.task_id, "ana", last_n=1)
    finally:
        await queue.stop()

    assert enqueued.workdir is not None and Path(enqueued.workdir).is_dir()
    assert reaches == [ChildReach(workdir=enqueued.workdir, parent_workspace=grant)]
    assert row.grant_parent_workspace is grant
    assert inspection is not None and inspection.task.grant_parent_workspace is grant
    # El hijo sabe dónde está y qué alcanza.
    assert enqueued.workdir in child.tasks[0]
    assert (f"`{ws}`" in child.tasks[0]) is grant


async def test_a_workdir_that_cannot_be_created_fails_without_a_trace(
    ws: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (ws / "dwss" / "aaaaaaaa").rmdir()
    (ws / "dwss").rmdir()
    (ws / "dwss").write_text("soy un fichero")
    queue, store, _ = _queue(ws, tmp_path, _Child(_OK))
    await queue.start()
    try:
        with caplog.at_level(logging.ERROR), pytest.raises(WorkdirUnavailable):
            await _enqueue(queue)
        rows = await store.list_by_status(["queued", "running", "delivered"])
    finally:
        await queue.stop()

    assert rows == [] and queue.snapshot_inflight("ana") == []
    assert "background task workdir unavailable" in caplog.text


@pytest.mark.parametrize(
    ("initial", "on_resume", "expected"),
    [(False, False, False), (False, True, True), (True, False, True), (True, True, True)],
)
async def test_resume_keeps_or_adds_the_grant_and_never_removes_it(
    ws: Path, tmp_path: Path, initial: bool, on_resume: bool, expected: bool
) -> None:
    child = _Child(_NEEDS_INPUT, _OK)
    queue, store, reaches = _queue(ws, tmp_path, child)
    await queue.start()
    try:
        enqueued = await _enqueue(queue, grant_parent_workspace=initial)
        await _until(store, enqueued.task_id, "awaiting_input")
        # Reinicio en el medio: el permiso sale de la fila, no de la memoria.
        await queue.stop()
        await queue.start()
        outcome = await queue.resume(
            enqueued.task_id, "ana", "Listo", grant_parent_workspace=on_resume
        )
        assert outcome.outcome == "resumed"
        row = await _until(store, enqueued.task_id, "delivered")
    finally:
        await queue.stop()

    assert reaches[-1] == ChildReach(workdir=enqueued.workdir or "", parent_workspace=expected)
    assert row.grant_parent_workspace is expected
    assert child.tasks[-1].startswith("Listo")
    # El alcance vigente va con la respuesta.
    assert (f"`{ws}`" in child.tasks[-1]) is expected


async def test_a_rejected_resume_does_not_grant(ws: Path, tmp_path: Path) -> None:
    queue, store, _ = _queue(ws, tmp_path, _Child(_NEEDS_INPUT))
    await queue.start()
    try:
        enqueued = await _enqueue(queue)
        await _until(store, enqueued.task_id, "awaiting_input")
        outcome = await queue.resume(
            enqueued.task_id, "ana", "x", target_agent_id="otro", grant_parent_workspace=True
        )
        row = await store.get(enqueued.task_id, "ana")
    finally:
        await queue.stop()

    assert outcome.outcome == "target_mismatch"
    assert row is not None and row.grant_parent_workspace is False


async def test_an_existing_database_gains_the_column_and_keeps_its_rows(tmp_path: Path) -> None:
    path = tmp_path / "bg.db"
    store = SQLiteBackgroundTaskStore(path)
    await store.open()
    await store.close()
    with sqlite3.connect(path) as db:
        db.execute("ALTER TABLE bg_tasks DROP COLUMN grant_parent_workspace")
        db.execute(
            "INSERT INTO bg_tasks (caller_agent_id, target_agent_id, prompt, max_iterations, "
            "timeout_seconds, status, created_at) VALUES ('ana', 'r', 'viejo', 1, 1, "
            "'delivered', '2027-01-01T00:00:00+00:00')"
        )

    for _ in range(2):  # abrir dos veces: la segunda no vuelve a alterar
        await store.open()
        row = await store.get("bg-1000", "ana")
        await store.close()

    assert row is not None and row.prompt == "viejo"
    assert row.grant_parent_workspace is False


# --- la tool ----------------------------------------------------------------------------------


def _delegate(queue) -> DelegateTool:
    return DelegateTool(
        allowed_targets=["r"],
        max_iterations_per_sub=5,
        timeout_seconds=30,
        caller_agent_id="ana",
        caller_container=MagicMock(get_turn_scope=MagicMock(return_value=None)),
        queue=queue,
    )


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ({}, False),
        ({"grant_parent_workspace": True}, True),
        ({"grant_parent_workspace": "true"}, True),
        ({"grant_parent_workspace": False}, False),
        ({"grant_parent_workspace": "false"}, False),
        ({"grant_parent_workspace": None}, False),
        ({"grant_parent_workspace": "no"}, False),
    ],
)
async def test_delegate_passes_the_grant_and_it_is_off_by_default(args: dict, expected: bool):
    queue = MagicMock()
    queue.enqueue = AsyncMock(
        return_value=EnqueuedTask(task_id="bg-1", workdir="/ws/dwss/aaaaaaaa")
    )
    queue.resume = AsyncMock(return_value=ResumeOutcome(outcome="resumed", task_id="bg-1"))
    tool = _delegate(queue)

    await tool.execute(agent_id="r", task="x", **args)
    await tool.execute(resume="bg-1", task="x", **args)

    assert queue.enqueue.await_args_list[0].kwargs["grant_parent_workspace"] is expected
    assert queue.resume.await_args_list[0].kwargs["grant_parent_workspace"] is expected


async def test_delegate_reports_a_missing_workdir() -> None:
    queue = MagicMock()
    queue.enqueue = AsyncMock(side_effect=WorkdirUnavailable("/ws/dwss"))

    result = await _delegate(queue).execute(agent_id="r", task="x")

    payload = json.loads(result.output)
    assert result.success is False
    assert payload["reason"] == "workdir_unavailable"
    assert "working directory" in payload["summary"]


def test_grant_schema_says_when_to_use_it() -> None:
    prop = DelegateTool.parameters_schema["properties"]["grant_parent_workspace"]  # type: ignore[index]

    assert prop["type"] == "boolean" and prop["default"] is False
    assert "ONLY when the task is to edit files in place" in prop["description"]
    assert "leave it false" in prop["description"]


# --- el hijo no puede delegar -----------------------------------------------------------------


@pytest.mark.parametrize("with_reach", [True, False])
async def test_a_child_cannot_run_the_delegation_tools_even_if_it_names_them(
    ws: Path, with_reach: bool
) -> None:
    """Nombrando ``delegate``, el hijo le prestaría el workspace del padre a un nieto y saldría
    de su directorio."""
    resolve, caller = _resolver(ws)
    queue = MagicMock(enqueue=AsyncMock())
    caller.tools.register(_delegate(queue))
    caller.tools.register(BackgroundTasksTool(queue=queue, caller_agent_id="ana"))
    calls = [
        ("delegate", {"agent_id": "r", "task": "leé", "grant_parent_workspace": True}),
        ("background_tasks", {"action": "list"}),
    ]
    caller.llm.complete = AsyncMock(
        side_effect=[
            LLMResponse(
                tool_calls=[
                    {"id": name, "function": {"name": name, "arguments": json.dumps(args)}}
                    for name, args in calls
                ]
            ),
            LLMResponse.of_text("listo"),
        ]
    )
    child = resolve(
        "ana", "r", ChildReach(workdir=str(ws / "dwss" / "aaaaaaaa")) if with_reach else None
    )
    assert child is not None
    child._cfg = child._cfg.model_copy(update={"request_delay_seconds": 0})

    assert await child.execute("t", None, max_iterations=3, timeout_seconds=10) == "listo"

    answers = [m for m in caller.llm.complete.await_args_list[1].args[0] if m.role is Role.TOOL]
    assert [m.tool_ok for m in answers] == [False, False]
    queue.enqueue.assert_not_awaited()
    queue.snapshot_inflight.assert_not_called()
