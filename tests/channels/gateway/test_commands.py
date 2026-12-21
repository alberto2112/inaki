"""Comandos slash del gateway: interceptados del texto del mensaje, sin turno ni LLM.

Operador: ``/help`` ``/model`` ``/effort`` ``/temperature`` ``/scheduler`` ``/backup`` ``/reload``.
Invitado: solo lectura de ``/model`` ``/effort`` ``/temperature`` y un ``/help`` con esos tres.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import json

import pytest

from inaki.channels.gateway.commands import parse
from inaki.kernel.ports.tool_port import ToolResult
from inaki.scheduler.domain.manual_run_result import ManualRunResult
from inaki.shared.channel_context import current_channel_context
from inaki.shared.errors import TaskNotFoundError
from tests.channels.gateway.factory import MARTA, Env, build
from tests.conftest import FakeIdentityGate


class FakeTools:
    """La tool ``config``: ``get`` devuelve ``path: valor``; ``set`` se registra."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.operators: list[bool] = []
        self.contexts: list[Any] = []
        self.backup: dict[str, Any] = {
            "id": "bk-000000000001",
            "state": "done",
            "sent": True,
            "size_human": "3.3 KB",
        }
        self.backup_error: str | None = None

    async def execute(
        self, tool_name: str, args: Mapping[str, Any], *, operator: bool
    ) -> ToolResult:
        kw = dict(args)
        self.calls.append({"tool": tool_name, **kw})
        self.operators.append(operator)
        self.contexts.append(current_channel_context())
        if tool_name == "backup":
            if self.backup_error:
                return ToolResult(
                    tool_name=tool_name, output="{}", success=False, error=self.backup_error
                )
            return ToolResult(tool_name=tool_name, output=json.dumps(self.backup), success=True)
        if kw["operation"] == "get":
            return ToolResult(tool_name=tool_name, output=f"{kw['path']}: actual", success=True)
        return ToolResult(
            tool_name=tool_name, output=f"{kw['path']} = {kw['value']!r}", success=True
        )


class FakeScheduler:
    def __init__(self) -> None:
        self.enabled: list[int] = []

    async def list_tasks(self) -> list[Any]:
        return []

    async def enable_task(self, task_id: int) -> None:
        if task_id != 7:
            raise TaskNotFoundError(task_id)
        self.enabled.append(task_id)


class FakeRunner:
    async def run_task_now(self, task_id: int) -> ManualRunResult:
        return ManualRunResult(task_id=task_id, success=True, output="hecho")


class FakeReloader:
    def __init__(self) -> None:
        self.calls = 0

    def request_reload(self) -> list[str]:
        self.calls += 1
        return ["llm.temperature: 0.2"]


@pytest.fixture
def tools() -> FakeTools:
    return FakeTools()


@pytest.fixture
def scheduler() -> FakeScheduler:
    return FakeScheduler()


@pytest.fixture
def reloader() -> FakeReloader:
    return FakeReloader()


@pytest.fixture
async def env(
    tmp_path: Path,
    fake_identity_gate: FakeIdentityGate,
    tools: FakeTools,
    scheduler: FakeScheduler,
    reloader: FakeReloader,
) -> AsyncIterator[Env]:
    async with build(
        tmp_path,
        fake_identity_gate,
        tools=tools,
        schedule_task=scheduler,
        manual_task_runner=FakeRunner(),
        reloader=reloader,
    ) as e:
        yield e


async def _send(e: Env, text: str, *, guest: bool = False) -> tuple[dict[str, Any], str]:
    """Manda ``text`` en una sesión nueva; devuelve el JSON de la respuesta y el texto del
    mensaje del asistente publicado."""
    headers = e.headers_luis if guest else e.headers
    sid = await e.create_session(headers)
    r = await e.http.post(f"/v1/sessions/{sid}/messages", json={"texto": text}, headers=headers)
    assert r.status_code == 202, r.text
    replies = [
        p["message"]
        for t, p in e.events
        if t == "message.created" and p["session_id"] == sid and p["message"]["role"] == "assistant"
    ]
    assert len(replies) == 1, replies
    return r.json(), replies[0]["content"]


# --- parse ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/model", ("model", [])),
        ("  /Model openai gpt-5 ", ("model", ["openai", "gpt-5"])),
        ("/scheduler run 3", ("scheduler", ["run", "3"])),
        ("/backup export datos config", ("backup", ["export", "datos", "config"])),
        ("/foo bar", None),
        ("hola /model", None),
        ("/", None),
        ("", None),
    ],
)
def test_parse(text: str, expected: tuple[str, list[str]] | None) -> None:
    command = parse(text)
    assert (None if command is None else (command.name, command.args)) == expected


# --- no es un turno -------------------------------------------------------------------


async def test_command_is_not_a_turn_and_is_stored(env: Env) -> None:
    body, reply = await _send(env, "/temperature")
    assert body == {"estado": "comando"}
    assert reply == "llm.temperature: actual"
    assert not env.run_agent.has_started.is_set()
    assert "turn.started" not in env.kinds()
    assert env.query(env.db_history, "SELECT role, content FROM history ORDER BY id") == [
        ("user", "/temperature"),
        ("assistant", "llm.temperature: actual"),
    ]


async def test_unknown_slash_goes_to_the_llm(env: Env) -> None:
    sid = await env.create_session()
    r = await env.send(sid, "/foo bar")
    assert r.json()["estado"] == "iniciado"
    await env.wait_for()
    assert env.run_agent.has_started.is_set()


# --- operador ---------------------------------------------------------------------------


async def test_operator_help_lists_all_seven(env: Env) -> None:
    _, reply = await _send(env, "/help")
    for name in ("/model", "/effort", "/temperature", "/scheduler", "/backup", "/reload", "/help"):
        assert name in reply


@pytest.mark.parametrize("guest", [False, True])
async def test_help_is_markdown_with_one_bullet_per_command(env: Env, guest: bool) -> None:
    _, reply = await _send(env, "/help", guest=guest)
    assert reply.startswith("**")
    commands = [line for line in reply.splitlines() if "/" in line and not line.startswith("**")]
    assert commands
    for line in commands:
        assert line.startswith("- `/"), line
        assert "` — " in line, line


async def test_operator_model_reads_provider_and_model(env: Env, tools: FakeTools) -> None:
    _, reply = await _send(env, "/model")
    assert reply == "llm.provider: actual\nllm.model: actual"


async def test_operator_sets_with_session_context(env: Env, tools: FakeTools) -> None:
    _, reply = await _send(env, "/model openai gpt-5")
    assert reply == "llm = {'provider': 'openai', 'model': 'gpt-5'}"
    assert tools.operators[-1] is True
    assert tools.calls[-1] == {
        "tool": "config",
        "operation": "set",
        "path": "llm",
        "value": {"provider": "openai", "model": "gpt-5"},
    }
    context = tools.contexts[-1]
    assert (context.channel_type, context.user_id) == ("gateway", "marta")
    assert context.chat_id


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/effort off", "llm.reasoning_effort = None"),
        ("/temperature 0,3", "llm.temperature = 0.3"),
        ("/temperature caliente", "Valor inválido para /temperature: 'caliente'."),
        ("/effort alto medio", "Uso: /effort <nivel|off>"),
    ],
)
async def test_operator_set_variants(env: Env, text: str, expected: str) -> None:
    _, reply = await _send(env, text)
    assert reply == expected


async def test_operator_scheduler(env: Env, scheduler: FakeScheduler) -> None:
    assert (await _send(env, "/scheduler list"))[1] == "No hay tareas programadas."
    assert (await _send(env, "/scheduler enable 7"))[1] == "Tarea 7 habilitada."
    assert scheduler.enabled == [7]
    assert (await _send(env, "/scheduler enable 8"))[1] == "Tarea 8 no encontrada."
    assert (await _send(env, "/scheduler run 7"))[1] == (
        "Tarea 7 ejecutada — agenda intacta.\n\nhecho"
    )
    assert (await _send(env, "/scheduler"))[1].startswith("Uso:")


async def test_operator_backup_exports_this_agent_and_delivers_it_here(
    env: Env, tools: FakeTools
) -> None:
    sid = await env.create_session()
    r = await env.http.post(
        f"/v1/sessions/{sid}/messages",
        json={"texto": "/backup export subagentes extensiones datos config workspace"},
        headers=env.headers,
    )
    assert r.json() == {"estado": "comando"}
    assert tools.operators[-1] is True
    assert tools.calls[-1] == {
        "tool": "backup",
        "operation": "export",
        "agents": ["dev"],
        "sub_agents": "needed",
        "extensions": "needed",
        "config": True,
        "workspace": "referenced",
        "send": True,
    }
    context = tools.contexts[-1]
    assert (context.channel_type, context.user_id, context.chat_id) == ("gateway", "marta", sid)
    assert context.reply_to == f"marta/{sid}"
    stored = env.query(env.db_history, "SELECT role, content FROM history ORDER BY id")
    assert stored[-1] == ("assistant", "Copia bk-000000000001 enviada (3.3 KB).")


async def test_operator_backup_with_every_switch_off(env: Env, tools: FakeTools) -> None:
    await _send(env, "/backup export")
    assert tools.calls[-1] == {
        "tool": "backup",
        "operation": "export",
        "agents": ["dev"],
        "sub_agents": [],
        "extensions": [],
        "databases": [],
        "config": False,
        "workspace": "none",
        "send": True,
    }


async def test_operator_backup_still_running_says_how_to_get_it(env: Env, tools: FakeTools) -> None:
    tools.backup = {"id": "bk-000000000002", "state": "running", "sent": False}
    _, reply = await _send(env, "/backup export datos")
    assert reply == (
        "La copia bk-000000000002 sigue en curso. Cuando termine, mandá "
        "/backup send bk-000000000002 para recibirla aquí."
    )
    _, reply = await _send(env, "/backup send bk-000000000002")
    assert tools.calls[-1] == {"tool": "backup", "operation": "send", "job_id": "bk-000000000002"}


async def test_operator_backup_of_every_agent(env: Env, tools: FakeTools) -> None:
    await _send(env, "/backup export agentes=todos subagentes datos workspace")
    assert tools.calls[-1] == {
        "tool": "backup",
        "operation": "export",
        "sub_agents": "needed",
        "extensions": [],
        "config": False,
        "workspace": "all",
        "send": True,
    }


async def test_operator_backup_of_chosen_agents(env: Env, tools: FakeTools) -> None:
    await _send(env, "/backup export agentes=dev,Ana datos")
    call = tools.calls[-1]
    assert call["agents"] == ["dev", "Ana"]  # names keep their case, in order
    assert call["workspace"] == "none" and "databases" not in call


@pytest.mark.parametrize(
    "text",
    [
        "/backup export agentes=",
        "/backup export agentes=dev,",
        "/backup export agentes=a agentes=b",
    ],
)
async def test_operator_backup_rejects_a_bad_agent_list(
    env: Env, tools: FakeTools, text: str
) -> None:
    _, reply = await _send(env, text)
    assert reply.startswith("Lista de agentes inválida")
    assert tools.calls == []


async def test_operator_backup_errors_and_usage(env: Env, tools: FakeTools) -> None:
    tools.backup_error = "'x.zip' supera el límite de 50 MB. No se envió nada."
    assert (await _send(env, "/backup export datos"))[1] == tools.backup_error
    calls = len(tools.calls)
    assert (await _send(env, "/backup export fotos"))[1].startswith("Opción desconocida: fotos.")
    assert (await _send(env, "/backup"))[1].startswith("Uso:")
    assert (await _send(env, "/backup send"))[1].startswith("Uso:")
    assert len(tools.calls) == calls


async def test_operator_reload(env: Env, reloader: FakeReloader) -> None:
    _, reply = await _send(env, "/reload")
    assert reloader.calls == 1
    assert reply == (
        "Reiniciando daemon...\nSe descartan los cambios de runtime:\n- llm.temperature: 0.2"
    )


# --- invitado ---------------------------------------------------------------------------


async def test_guest_help_lists_only_the_three(env: Env) -> None:
    _, reply = await _send(env, "/help", guest=True)
    for name in ("/model", "/effort", "/temperature", "/help"):
        assert name in reply
    assert "/scheduler" not in reply
    assert "/backup" not in reply
    assert "/reload" not in reply


@pytest.mark.parametrize("command", ["/model", "/effort", "/temperature"])
async def test_guest_reads(env: Env, tools: FakeTools, command: str) -> None:
    _, reply = await _send(env, command, guest=True)
    assert "actual" in reply
    assert all(c["operation"] == "get" for c in tools.calls)
    # The guest is not operator: the executor receives it, and lets `get` through.
    assert tools.operators and not any(tools.operators)


@pytest.mark.parametrize("command", ["/model gpt-5", "/effort high", "/temperature 1"])
async def test_guest_cannot_set(env: Env, tools: FakeTools, command: str) -> None:
    _, reply = await _send(env, command, guest=True)
    assert reply.startswith("Solo lectura")
    assert tools.calls == []


@pytest.mark.parametrize("command", ["/reload", "/scheduler list", "/backup export datos"])
async def test_guest_operator_only(
    env: Env, reloader: FakeReloader, scheduler: FakeScheduler, tools: FakeTools, command: str
) -> None:
    _, reply = await _send(env, command, guest=True)
    assert reply == f"{command.split()[0]} no está disponible para tu rol."
    assert reloader.calls == 0
    assert tools.calls == []


async def test_drain_waits_for_a_command_reply(env: Env) -> None:
    """``/reload`` dispara el reinicio antes de su respuesta: el drenaje espera a que se guarde."""
    import asyncio

    sid = await env.create_session()
    session = await env.app.state.sessions.get("marta", sid)
    door = asyncio.Event()
    entered = asyncio.Event()

    async def reply() -> str:
        entered.set()  # el reload se pide acá, con el comando ya admitido
        await door.wait()
        return "Reiniciando daemon..."

    turns = env.app.state.turns
    sent = asyncio.create_task(turns.command(MARTA, session, "/reload", reply))
    await entered.wait()
    drained = asyncio.create_task(turns.drain(5.0))
    await asyncio.sleep(0.05)
    assert not drained.done()
    door.set()
    await drained
    assert (await sent).status == "comando"
    assert ("assistant", "Reiniciando daemon...") in env.query(
        env.db_history, "SELECT role, content FROM history"
    )
