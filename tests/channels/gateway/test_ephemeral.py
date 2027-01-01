"""Turno efímero del canal gateway: ``POST /v1/ephemeral/turn`` y ``DELETE /v1/ephemeral/{id}``.

El contexto vive solo en el dispositivo: el servidor recibe el historial en cada turno, lo
cuenta por el stream de la propia petición y no deja rastro (ni ``history.db``, ni
``eventos``, ni logs con contenido). Solo los adjuntos temporales tocan el disco.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from inaki.channels.gateway.ephemeral_attachments import EphemeralStore
from inaki.channels.gateway.app import create_app
from inaki.channels.gateway.ephemerals import ContentlessTracer
from inaki.channels.gateway.errors import ErrorApi
from inaki.channels.gateway.store import SqliteDevices
from inaki.kernel.domain.conversation_state import ConversationState
from inaki.kernel.domain.identity import UserRole, ResolvedUser
from inaki.kernel.ports.turn_tracer_port import ITurnTracer
from inaki.kernel.run_agent import InjectedTurn
from inaki.memory.adapters.sqlite_history_store import SQLiteHistoryStore
from inaki.shared.errors import TranscriptionError
from inaki.shared.message import Message, Role
from tests.channels.gateway.conftest import fake_agent, link_async
from tests.channels.gateway.test_media import FakeTranscriber
from tests.conftest import FakeIdentityGate

MARTA = ResolvedUser(user_id="marta", name="Marta", role=UserRole.OPERATOR, agents=None)
LUIS = ResolvedUser(user_id="luis", name="Luis", role=UserRole.GUEST, agents=("dev",))
EPH = "eph-0123456789"
JPEG = b"\xff\xd8\xff\xe0fake-jpeg-bytes"


class FakeEphemeralAgent:
    """``run_agent`` con ``execute_injected`` guionado: ``pasos`` corre dentro del turno,
    ``espera`` lo retiene y ``drain`` hace lo que el kernel (vaciar la cola in-flight)."""

    def __init__(self, response: str = "hola humano") -> None:
        self.response = response
        self.steps: Callable[[Any], Awaitable[None]] | None = None
        self.error: BaseException | None = None
        self.wait: asyncio.Event | None = None
        self.has_started = asyncio.Event()
        self.calls: list[dict[str, Any]] = []
        # Corre tras vaciar la cola del turno ``i`` (0 = el original): lo que se encola acá
        # llega "tarde", cuando el kernel ya pasó su último checkpoint.
        self.after_drain: Callable[[int], Awaitable[None]] | None = None

    async def execute_injected(self, **kw: Any) -> InjectedTurn:
        self.calls.append(kw)
        self.has_started.set()
        if self.steps is not None:
            await self.steps(kw["intermediate_sink"])
        if self.wait is not None:
            await self.wait.wait()
        if self.error is not None:
            raise self.error
        drained = await kw["inflight"].pending()
        if self.after_drain is not None:
            await self.after_drain(len(self.calls) - 1)
        new = [
            Message(role=Role.USER, content=kw["user_input"]),
            *drained,
            Message(role=Role.ASSISTANT, content=self.response),
        ]
        return InjectedTurn(
            response=self.response,
            new_messages=new,
            status=ConversationState(sticky_tools={"web_search": 2}),
        )


class Env:
    def __init__(
        self,
        app: Any,
        http: httpx.AsyncClient,
        run_agent: FakeEphemeralAgent,
        history: SQLiteHistoryStore,
        headers: dict[str, str],
        headers_luis: dict[str, str],
        workspace: Path,
        transcriber: FakeTranscriber,
    ) -> None:
        self.app = app
        self.http = http
        self.run_agent = run_agent
        self.history = history
        self.headers = headers
        self.headers_luis = headers_luis
        self.workspace = workspace
        self.transcriber = transcriber

    @property
    def root(self) -> Path:
        return self.workspace / "gateway" / "efimeras"

    @staticmethod
    def data(**extra: Any) -> dict[str, Any]:
        base: dict[str, Any] = {
            "agent_id": "dev",
            "eph_id": EPH,
            "historial": [],
            "estado": None,
            "texto": "hola",
        }
        base.update(extra)
        return base

    async def turn(self, headers: dict[str, str] | None = None, **extra: Any) -> httpx.Response:
        return await self.http.post(
            "/v1/ephemeral/turn",
            json=self.data(**extra),
            headers=headers or self.headers,
        )

    async def multipart_turn(
        self,
        files: list[tuple[str, tuple[str, bytes, str]]],
        headers: dict[str, str] | None = None,
        **extra: Any,
    ) -> httpx.Response:
        parts: list[Any] = [("datos", (None, json.dumps(self.data(**extra))))]
        parts.extend(files)
        return await self.http.post(
            "/v1/ephemeral/turn", files=parts, headers=headers or self.headers
        )


def sse(text: str) -> list[tuple[str, dict[str, Any]]]:
    """Los eventos de un cuerpo SSE (los comentarios ``: ping`` no cuentan)."""
    output = []
    for block in text.split("\n\n"):
        event, data = None, None
        for line in block.splitlines():
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: "):
                data = json.loads(line[6:])
        if event is not None:
            output.append((event, data or {}))
    return output


def kinds(text: str) -> list[str]:
    return [t for t, _ in sse(text)]


@pytest.fixture
async def env(
    tmp_path: Path, fake_identity_gate: FakeIdentityGate, history: SQLiteHistoryStore
) -> AsyncIterator[Env]:
    run_agent = FakeEphemeralAgent()
    transcriber = FakeTranscriber()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    store = SqliteDevices(tmp_path / "gateway.db")
    agents = {
        aid: fake_agent(
            aid,
            history,
            run_agent=run_agent,
            workspace=workspace,
            transcribe_audio=transcriber,
        )
        for aid in ("dev", "ana")
    }
    app = create_app(
        store=store,
        identity_gate=fake_identity_gate,
        agents=agents,  # type: ignore[arg-type]
        rate_limit_per_minute=10000,
        sse_heartbeat_seconds=0.05,
    )
    headers = await link_async(store, fake_identity_gate, MARTA, "dev-m", "tok-marta")
    headers_luis = await link_async(store, fake_identity_gate, LUIS, "dev-l", "tok-luis")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gateway"
    ) as http:
        yield Env(app, http, run_agent, history, headers, headers_luis, workspace, transcriber)
        await app.state.ephemerals.drain(0.5)


# --- el stream ------------------------------------------------------------------------


async def test_stream_closes_with_final_with_new_messages_and_state(env: Env) -> None:
    async def steps(sink: Any) -> None:
        await sink.thinking()
        await sink.tool_started("web_search")
        await sink.tool_finished("web_search", True)
        await sink.emit("voy a buscar")

    env.run_agent.steps = steps

    r = await env.turn(texto="qué hora es")

    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert kinds(r.text) == [
        "turn.started",
        "turn.thinking",
        "tool.started",
        "tool.finished",
        "turn.intermediate",
        "final",
    ]
    assert "\nid: " not in r.text and not r.text.startswith("id: ")  # ninguno es durable
    final = sse(r.text)[-1][1]
    assert final["respuesta"] == "hola humano"
    assert [(m["role"], m["content"]) for m in final["mensajes_nuevos"]] == [
        ("user", "qué hora es"),
        ("assistant", "hola humano"),
    ]
    assert final["estado"] == {"sticky_skills": {}, "sticky_tools": {"web_search": 2}}
    assert sse(r.text)[2][1]["name"] == "web_search"


async def test_history_arrives_as_as_sent(env: Env) -> None:
    history: list[dict[str, Any]] = [
        {"role": "user", "content": "uno"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "x"}}],
            "timestamp": "2026-12-01T10:00:00+00:00",
        },
        {"role": "tool", "content": "res", "tool_call_id": "c1", "id": None},
        {"role": "assistant", "content": "dos"},
    ]
    r = await env.turn(historial=history, estado={"sticky_tools": {"a": 1}})
    assert r.status_code == 200

    kw = env.run_agent.calls[0]
    received = kw["history"]
    assert [m.role for m in received] == [Role.USER, Role.ASSISTANT, Role.TOOL, Role.ASSISTANT]
    assert received[1].tool_calls == history[1]["tool_calls"]
    assert received[2].tool_call_id == "c1"
    assert kw["status"] == ConversationState(sticky_tools={"a": 1})


async def test_turn_receives_identity_operator_and_scope_ephemeral(env: Env) -> None:
    await env.turn()
    kw = env.run_agent.calls[0]
    assert kw["channel"] == "gateway"
    assert kw["chat_id"] == f"eph:{EPH}"
    assert kw["identity"] == ("user", "marta")
    assert kw["is_operator"] is True
    assert kw["user_input"] == "hola"
    ctx = kw["ctx"]
    assert (ctx.channel_type, ctx.user_id, ctx.chat_id) == ("gateway", "marta", f"eph:{EPH}")
    assert ctx.reply_to is None
    assert ctx.ephemeral is True

    await env.turn(headers=env.headers_luis, eph_id="eph-luis-0001")
    assert env.run_agent.calls[1]["is_operator"] is False


async def test_does_not_leave_trace_in_history_nor_in_events(env: Env) -> None:
    await env.turn()
    assert await env.history.load_page("dev", "gateway", f"eph:{EPH}", None, 10) == []
    assert await env.app.state.sessions.events_since("marta", 0) == []
    assert env.app.state.hub.subscribers("marta") == 0


async def test_failure_turn_exits_classified_without_text_exception(
    env: Env,
) -> None:
    env.run_agent.error = RuntimeError("clave-secreta-sk-123")
    r = await env.turn()
    assert r.status_code == 200
    assert sse(r.text)[-1] == ("turn.failed", {"error_clase": "exception"})
    assert "clave-secreta" not in r.text

    env.run_agent.error = TimeoutError()
    r = await env.turn()
    assert sse(r.text)[-1] == ("turn.failed", {"error_clase": "timeout"})


async def test_heartbeat_while_turn_runs(env: Env) -> None:
    async def slow(_: Any) -> None:
        await asyncio.sleep(0.25)

    env.run_agent.steps = slow
    r = await env.turn()
    assert r.text.count(": ping") >= 2
    assert kinds(r.text)[-1] == "final"


# --- validación -----------------------------------------------------------------------


@pytest.mark.parametrize("eph_id", ["corto", "con espacios 123", "x" * 65, "../../etc/passw"])
async def test_eph_id_invalid_is_422(env: Env, eph_id: str) -> None:
    r = await env.turn(eph_id=eph_id)
    assert r.status_code == 422
    assert r.json()["error"] == "solicitud_invalida"
    assert env.run_agent.calls == []


async def test_role_invalid_is_422(env: Env) -> None:
    for role in ("hacker", "system"):
        r = await env.turn(historial=[{"role": role, "content": "x"}])
        assert r.status_code == 422, role
    assert env.run_agent.calls == []


async def test_thinking_and_provider_content_rejected(env: Env) -> None:
    for field, value in (("thinking", "pienso"), ("provider_content", {"a": 1})):
        r = await env.turn(historial=[{"role": "assistant", "content": "x", field: value}])
        assert r.status_code == 422, field
        assert field in r.json()["detalle"]


async def test_too_many_messages_is_422_with_reason(env: Env) -> None:
    from inaki.channels.gateway.ephemerals import HISTORY_MAX_MESSAGES

    history = [{"role": "user", "content": "x"}] * (HISTORY_MAX_MESSAGES + 1)
    r = await env.turn(historial=history)
    assert r.status_code == 422
    assert r.json()["error"] == "historial_demasiado_grande"
    assert str(HISTORY_MAX_MESSAGES) in r.json()["detalle"]


async def test_history_too_heavy_is_422_with_reason(env: Env) -> None:
    from inaki.channels.gateway.ephemerals import HISTORY_MAX_BYTES

    history = [{"role": "user", "content": "x" * (HISTORY_MAX_BYTES // 2 + 10)}] * 2
    r = await env.turn(historial=history)
    assert r.status_code == 422
    assert r.json()["error"] == "historial_demasiado_grande"
    assert env.run_agent.calls == []


async def test_state_invalid_is_422(env: Env) -> None:
    r = await env.turn(estado={"sticky_tools": {"a": "no-es-un-entero"}})
    assert r.status_code == 422


async def test_agent_foreign_or_nonexistent_is_404(env: Env) -> None:
    r = await env.turn(headers=env.headers_luis, agent_id="ana")  # LUIS solo tiene dev
    assert r.status_code == 404
    assert r.json()["error"] == "agente_no_disponible"
    r = await env.turn(agent_id="zzz")
    assert r.status_code == 404
    assert env.run_agent.calls == []


async def test_without_bearer_is_401(env: Env) -> None:
    r = await env.http.post("/v1/ephemeral/turn", json=env.data())
    assert r.status_code == 401


async def test_without_text_nor_media_is_422(env: Env) -> None:
    r = await env.turn(texto="  ")
    assert r.status_code == 422


# --- in-flight ------------------------------------------------------------------------


async def test_second_post_during_turn_goes_to_queue_and_replies_ack(
    env: Env,
) -> None:
    env.run_agent.wait = asyncio.Event()
    first = asyncio.create_task(env.turn(texto="primero"))
    await asyncio.wait_for(env.run_agent.has_started.wait(), 2)

    second = await env.turn(texto="ah, y también esto")
    assert second.status_code == 200
    assert kinds(second.text) == ["inflight.ack"]
    assert len(env.run_agent.calls) == 1  # no arrancó otro turno

    env.run_agent.wait.set()
    r = await first
    final = sse(r.text)[-1][1]
    assert [(m["role"], m["content"]) for m in final["mensajes_nuevos"]] == [
        ("user", "primero"),
        ("user", "ah, y también esto"),
        ("assistant", "hola humano"),
    ]
    assert await env.history.load_page("dev", "gateway", f"eph:{EPH}", None, 10) == []


async def test_same_eph_id_other_user_does_not_leak_in_turn(env: Env) -> None:
    env.run_agent.wait = asyncio.Event()
    first = asyncio.create_task(env.turn(texto="de marta"))
    await asyncio.wait_for(env.run_agent.has_started.wait(), 2)

    foreign = asyncio.create_task(env.turn(headers=env.headers_luis, texto="de luis"))
    await asyncio.sleep(0.05)
    assert len(env.run_agent.calls) == 2  # turno propio de luis, no ack en el de marta

    env.run_agent.wait.set()
    r1, r2 = await asyncio.gather(first, foreign)
    contents = [m["content"] for m in sse(r1.text)[-1][1]["mensajes_nuevos"]]
    assert "de luis" not in contents
    assert kinds(r2.text)[-1] == "final"


async def test_after_finish_turn_eph_id_returns_to_accept_turns(env: Env) -> None:
    await env.turn()
    r = await env.turn(texto="otra")
    assert kinds(r.text)[-1] == "final"
    assert len(env.run_agent.calls) == 2


async def test_stop_cancels_turn_ephemeral_and_counts(env: Env) -> None:
    env.run_agent.wait = asyncio.Event()
    first = asyncio.create_task(env.turn())
    await asyncio.wait_for(env.run_agent.has_started.wait(), 2)

    await env.app.state.ephemerals.drain(0.05)
    r = await asyncio.wait_for(first, 2)
    assert sse(r.text)[-1] == ("turn.failed", {"error_clase": "cancelado"})

    r = await env.turn()  # ya no se aceptan turnos
    assert r.status_code == 503
    env.app.state.ephemerals.reopen()


# --- tracer ---------------------------------------------------------------------------


class _Recorder(ITurnTracer):
    def __init__(self) -> None:
        self.context: dict[str, object] = {}
        self.events: list[tuple[str, dict[str, object]]] = []

    def bind(self, **context: object) -> ITurnTracer:
        child = _Recorder()
        child.context = {**self.context, **context}
        child.events = self.events
        return child

    def trace(self, event: str, **fields: object) -> None:
        self.events.append((event, fields))


def test_tracer_discards_everything_that_can_carry_text_user() -> None:
    base = _Recorder()
    tracer = ContentlessTracer(base).bind(agent_id="dev", turn_id="t1", extra="secreto")
    tracer.trace("turn.start", user_input="mi clave", ephemeral=False, is_operator=True)
    tracer.trace(
        "prompt.assembled",
        system_prompt="soy el prompt",
        messages=[{"role": "user", "content": "hola"}],
        knowledge_chunks=2,
    )
    tracer.trace("llm.response", iteration=1, text="respuesta", tool_calls=["web"], thinking=True)
    tracer.trace("tool.call", tool="web", call_id="c1", args={"q": "secreto"})
    tracer.trace("tool.result", tool="web", call_id="c1", success=True, output="resultado")
    tracer.trace("turn.end", response="adiós", skip_persist=False)

    assert [e for e, _ in base.events] == [
        "turn.start",
        "prompt.assembled",
        "llm.response",
        "tool.call",
        "tool.result",
        "turn.end",
    ]
    forbidden = {"user_input", "system_prompt", "messages", "text", "args", "output", "response"}
    for _, fields in base.events:
        assert not forbidden & set(fields)
    assert base.events[0][1] == {"ephemeral": False, "is_operator": True}
    assert base.events[3][1] == {"tool": "web", "call_id": "c1"}
    assert base.events[4][1]["success"] is True
    assert base.events[1][1] == {"knowledge_chunks": 2}


def test_tracer_does_not_leave_move_content_with_other_name() -> None:
    base = _Recorder()
    tracer = ContentlessTracer(base)
    tracer.trace("evento.nuevo", cosa_inventada="texto del usuario", tool="x")
    assert base.events == [("evento.nuevo", {"tool": "x"})]
    child = tracer.bind(chat_id="eph:abc", texto_libre="no")
    child.trace("x")
    assert isinstance(child, ContentlessTracer)


async def test_turn_runs_with_tracer_without_content(env: Env) -> None:
    await env.turn()
    assert isinstance(env.run_agent.calls[0]["tracer"], ContentlessTracer)


# --- adjuntos temporales --------------------------------------------------------------


async def test_file_saves_in_dir_ephemeral_and_goes_as_block(
    env: Env,
) -> None:
    r = await env.multipart_turn(
        [("files[]", ("../../informe final.pdf", b"%PDF-1", "application/pdf"))], texto="mirá"
    )
    assert r.status_code == 200
    target = env.root / EPH
    saved = [p for p in target.iterdir() if not p.name.startswith(".")]
    assert len(saved) == 1
    assert saved[0].read_bytes() == b"%PDF-1"
    assert saved[0].name.endswith("informe final.pdf") and "/" not in saved[0].name
    text = env.run_agent.calls[0]["user_input"]
    assert str(saved[0]) in text and "mirá" in text and text.startswith("@file")
    # no entra en el almacén persistente (sha256 compartido): solo bajo efimeras/
    assert not [p for p in (env.workspace / "gateway").iterdir() if p.is_file()]


async def test_voice_transcribed_inside_block(env: Env) -> None:
    env.transcriber.text = "qué hora es"
    r = await env.http.post(
        "/v1/ephemeral/turn",
        files=[
            ("datos", (None, json.dumps(env.data(texto="")))),
            ("voz", ("nota.ogg", b"OggS-fake", "audio/ogg")),
        ],
        headers=env.headers,
    )
    assert r.status_code == 200
    text = env.run_agent.calls[0]["user_input"]
    assert text.startswith("@audio") and "qué hora es" in text
    assert env.transcriber.calls == [(b"OggS-fake", "audio/ogg")]


async def test_voice_that_cannot_transcribe_is_422_without_turn(env: Env) -> None:
    env.transcriber.error = TranscriptionError("boom-secreto")
    r = await env.http.post(
        "/v1/ephemeral/turn",
        files=[
            ("datos", (None, json.dumps(env.data(texto="")))),
            ("voz", ("nota.ogg", b"OggS-fake", "audio/ogg")),
        ],
        headers=env.headers,
    )
    assert r.status_code == 422
    assert r.json()["error"] == "transcripcion_fallida"
    assert "boom-secreto" not in r.text
    assert env.run_agent.calls == []


async def test_photo_goes_as_block_flat_without_process_photo(env: Env) -> None:
    r = await env.multipart_turn([("files[]", ("foto.jpg", JPEG, "image/jpeg"))], texto="quién es")
    assert r.status_code == 200
    text = env.run_agent.calls[0]["user_input"]
    assert text.startswith("@photo") and "quién es" in text


async def test_several_files_go_as_album(env: Env) -> None:
    r = await env.multipart_turn(
        [
            ("files[]", ("a.txt", b"uno", "text/plain")),
            ("files[]", ("b.txt", b"dos", "text/plain")),
        ]
    )
    assert r.status_code == 200
    assert env.run_agent.calls[0]["user_input"].startswith("@album (2 items)")


async def test_delete_owner_deletes_dir_whole(env: Env) -> None:
    await env.multipart_turn([("files[]", ("a.txt", b"uno", "text/plain"))])
    assert (env.root / EPH).is_dir()

    r = await env.http.delete(f"/v1/ephemeral/{EPH}", headers=env.headers)
    assert r.status_code == 204
    assert not (env.root / EPH).exists()


async def test_delete_foreign_or_unknown_is_404_and_does_not_delete(env: Env) -> None:
    await env.multipart_turn([("files[]", ("a.txt", b"uno", "text/plain"))])

    r = await env.http.delete(f"/v1/ephemeral/{EPH}", headers=env.headers_luis)
    assert r.status_code == 404
    assert (env.root / EPH).is_dir()

    r = await env.http.delete("/v1/ephemeral/no-existe-123", headers=env.headers)
    assert r.status_code == 404
    r = await env.http.delete("/v1/ephemeral/..", headers=env.headers)
    assert r.status_code == 404
    r = await env.http.delete(f"/v1/ephemeral/{EPH}")
    assert r.status_code == 401


async def test_upload_to_dir_other_user_is_409(env: Env) -> None:
    await env.multipart_turn([("files[]", ("a.txt", b"uno", "text/plain"))])
    r = await env.multipart_turn(
        [("files[]", ("b.txt", b"dos", "text/plain"))], headers=env.headers_luis
    )
    assert r.status_code == 409
    assert len(list((env.root / EPH).iterdir())) == 2  # .dueno + a.txt


# --- barrido --------------------------------------------------------------------------


def _old(path: Path, hours: float) -> None:
    t = time.time() - hours * 3600
    for p in [path, *path.iterdir()]:
        os.utime(p, (t, t))


async def test_sweep_deletes_expired_and_leaves_fresh(tmp_path: Path) -> None:
    file_store = EphemeralStore()
    ws = tmp_path / "ws"
    for name, hours in (("viejo-12345678", 30.0), ("fresco-1234567", 1.0)):
        await file_store.save(
            workspace=str(ws),
            user_id="marta",
            eph_id=name,
            name="a.txt",
            mime="text/plain",
            data=b"x",
        )
        _old(ws / "gateway" / "efimeras" / name, hours)

    deleted_items = await file_store.sweep([str(ws)], ttl_hours=24)

    assert deleted_items == 1
    assert not (ws / "gateway" / "efimeras" / "viejo-12345678").exists()
    assert (ws / "gateway" / "efimeras" / "fresco-1234567").is_dir()


async def test_sweep_does_not_touch_symlinks_nor_names_invalid(tmp_path: Path) -> None:
    file_store = EphemeralStore()
    ws = tmp_path / "ws"
    root = ws / "gateway" / "efimeras"
    root.mkdir(parents=True)
    outside = tmp_path / "afuera"
    outside.mkdir()
    (outside / "valioso.txt").write_text("no me borres")
    (root / "enlace-12345678").symlink_to(outside, target_is_directory=True)
    bad = root / "nombre malo"
    bad.mkdir()
    (bad / "x").write_text("x")
    loose_file = root / "suelto-12345678"
    loose_file.write_text("no es un directorio")
    for p in (outside, bad, loose_file):
        os.utime(p, (0, 0))

    deleted_items = await file_store.sweep([str(ws)], ttl_hours=24)

    assert deleted_items == 0
    assert (outside / "valioso.txt").read_text() == "no me borres"
    assert (root / "enlace-12345678").is_symlink()
    assert bad.is_dir() and loose_file.is_file()


async def test_sweep_without_dir_does_not_fail(tmp_path: Path) -> None:
    assert await EphemeralStore().sweep([str(tmp_path / "no-existe")], ttl_hours=24) == 0
    assert await EphemeralStore().sweep([""], ttl_hours=24) == 0


async def test_delete_rejected_symlink(tmp_path: Path) -> None:
    file_store = EphemeralStore()
    ws = tmp_path / "ws"
    root = ws / "gateway" / "efimeras"
    root.mkdir(parents=True)
    outside = tmp_path / "afuera"
    outside.mkdir()
    (outside / ".dueno").write_text("marta")
    (root / "enlace-12345678").symlink_to(outside, target_is_directory=True)

    assert await file_store.delete([str(ws)], "enlace-12345678", "marta") is False
    assert outside.is_dir()


# --- in-flight: incorporar y encadenar (L11) ---------------------------------------------


async def test_that_arrives_late_runs_turn_chained_in_same_stream(
    env: Env,
) -> None:
    async def late(i: int) -> None:
        if i == 0:
            for text in ("tarde uno", "tarde dos"):
                ack = await env.turn(texto=text)
                assert kinds(ack.text) == ["inflight.ack"]

    env.run_agent.after_drain = late
    previous = [{"role": "user", "content": "uno"}]

    r = await env.turn(texto="primero", historial=previous, estado={"sticky_tools": {"a": 1}})

    events = sse(r.text)
    assert kinds(r.text) == ["turn.started", "turn.started", "final"]
    assert len(env.run_agent.calls) == 2
    second = env.run_agent.calls[1]
    assert second["user_input"] == "tarde uno\ntarde dos"
    assert [(m.role, m.content) for m in second["history"]] == [
        (Role.USER, "uno"),
        (Role.USER, "primero"),
        (Role.ASSISTANT, "hola humano"),
    ]
    assert second["status"] == ConversationState(sticky_tools={"web_search": 2})
    assert second["inflight"] is env.run_agent.calls[0]["inflight"]
    final = events[-1][1]
    assert "no_incorporados" not in final
    assert [(m["role"], m["content"]) for m in final["mensajes_nuevos"]] == [
        ("user", "primero"),
        ("assistant", "hola humano"),
        ("user", "tarde uno\ntarde dos"),
        ("assistant", "hola humano"),
    ]
    assert final["estado"] == {"sticky_skills": {}, "sticky_tools": {"web_search": 2}}
    assert not env.app.state.ephemerals.running("marta", "dev", EPH)


async def test_messages_that_arrive_during_turn_chained_drains_that_turn(
    env: Env,
) -> None:
    async def late(i: int) -> None:
        if i == 0:
            await env.turn(texto="tarde")

    env.run_agent.after_drain = late
    env.run_agent.steps = None

    arrived = False

    async def steps(_: Any) -> None:
        nonlocal arrived
        if len(env.run_agent.calls) == 2 and not arrived:
            arrived = True
            await env.turn(texto="en el encadenado")

    env.run_agent.steps = steps
    r = await env.turn(texto="primero")

    assert len(env.run_agent.calls) == 2
    contents = [m["content"] for m in sse(r.text)[-1][1]["mensajes_nuevos"]]
    assert "en el encadenado" in contents  # lo incorporó el turno encadenado


async def test_chained_has_cap_three_and_rest_returns_in_final(
    env: Env,
) -> None:
    async def late(i: int) -> None:
        await env.turn(texto=f"tarde {i}")

    env.run_agent.after_drain = late
    r = await env.turn(texto="primero")

    assert len(env.run_agent.calls) == 4  # el original + 3 encadenados
    assert [e for e in kinds(r.text) if e == "turn.started"] == ["turn.started"] * 4
    final = sse(r.text)[-1]
    assert final[0] == "final"
    assert final[1]["no_incorporados"] == "tarde 3"
    assert env.run_agent.calls[3]["user_input"] == "tarde 2"
    assert not env.app.state.ephemerals.running("marta", "dev", EPH)


async def test_failure_after_ack_returns_text_in_turn_failed(env: Env) -> None:
    env.run_agent.wait = asyncio.Event()
    env.run_agent.error = RuntimeError("boom")
    first = asyncio.create_task(env.turn(texto="primero"))
    await asyncio.wait_for(env.run_agent.has_started.wait(), 2)
    for text in ("uno", "dos"):
        assert kinds((await env.turn(texto=text)).text) == ["inflight.ack"]

    env.run_agent.wait.set()
    r = await first

    assert sse(r.text)[-1] == (
        "turn.failed",
        {"error_clase": "exception", "no_incorporados": "uno\ndos"},
    )
    assert not env.app.state.ephemerals.running("marta", "dev", EPH)


async def test_failure_without_queue_does_not_add_no_unincorporated(env: Env) -> None:
    env.run_agent.error = RuntimeError("boom")
    r = await env.turn()
    assert sse(r.text)[-1] == ("turn.failed", {"error_clase": "exception"})


async def test_cancellation_per_drain_returns_messages_with_ack(
    env: Env,
) -> None:
    env.run_agent.wait = asyncio.Event()
    first = asyncio.create_task(env.turn(texto="primero"))
    await asyncio.wait_for(env.run_agent.has_started.wait(), 2)
    assert kinds((await env.turn(texto="no me pierdas")).text) == ["inflight.ack"]

    await env.app.state.ephemerals.drain(0.05)
    r = await asyncio.wait_for(first, 2)

    assert sse(r.text)[-1] == (
        "turn.failed",
        {"error_clase": "cancelado", "no_incorporados": "no me pierdas"},
    )
    env.app.state.ephemerals.reopen()


async def test_failure_in_turn_chained_also_returns_queued(
    env: Env,
) -> None:
    async def late(i: int) -> None:
        if i == 0:
            await env.turn(texto="tarde")
        if i == 1:
            await env.turn(texto="durante el segundo")
            raise RuntimeError("boom")

    env.run_agent.after_drain = late
    r = await env.turn(texto="primero")
    assert sse(r.text)[-1] == (
        "turn.failed",
        {"error_clase": "exception", "no_incorporados": "durante el segundo"},
    )


# --- validación: ids de tool_calls ----------------------------------------------------


@pytest.mark.parametrize("bad_id", [["x"], {"a": 1}, 7, None])
async def test_tool_call_id_must_be_string(env: Env, bad_id: Any) -> None:
    history = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": bad_id, "type": "function", "function": {"name": "x"}}],
        }
    ]
    r = await env.turn(historial=history)
    assert r.status_code == 422
    assert r.json()["error"] == "solicitud_invalida"
    assert "tool_calls" in r.json()["detalle"]
    assert env.run_agent.calls == []


@pytest.mark.parametrize("bad_id", [["x"], {"a": 1}, 7])
async def test_tool_call_id_must_be_a_string(env: Env, bad_id: Any) -> None:
    r = await env.turn(historial=[{"role": "tool", "content": "r", "tool_call_id": bad_id}])
    assert r.status_code == 422
    assert r.json()["error"] == "solicitud_invalida"


# --- borrado y adjuntos: robustez -----------------------------------------------------


async def test_failure_rmtree_is_500_controlled_without_trace(
    env: Env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import shutil

    await env.multipart_turn([("files[]", ("a.txt", b"uno", "text/plain"))])

    def broken(*_: Any, **__: Any) -> None:
        raise OSError(13, "permiso denegado en /ruta/secreta")

    monkeypatch.setattr(shutil, "rmtree", broken)
    caplog.set_level(logging.DEBUG)
    r = await env.http.delete(f"/v1/ephemeral/{EPH}", headers=env.headers)

    assert r.status_code == 500
    assert set(r.json()) == {"error", "detalle"}
    assert "secreta" not in r.text and "Traceback" not in r.text
    registries = [x for x in caplog.records if "efímera" in x.getMessage()]
    assert registries and all(x.exc_info is None for x in registries)
    assert any("PermissionError" in x.getMessage() for x in registries)


def _without_files(directory: Path) -> bool:
    return not directory.exists() or not [
        p for p in directory.iterdir() if not p.name.startswith(".")
    ]


async def _voice(env: Env, data: bytes = b"OggS-fake") -> httpx.Response:
    return await env.http.post(
        "/v1/ephemeral/turn",
        files=[
            ("datos", (None, json.dumps(env.data(texto="")))),
            ("voz", ("nota.ogg", data, "audio/ogg")),
        ],
        headers=env.headers,
    )


async def test_voice_not_transcribable_does_not_leave_files(env: Env) -> None:
    env.transcriber.error = TranscriptionError("boom")
    assert (await _voice(env)).status_code == 422
    assert not (env.root / EPH).exists()


async def test_voice_too_large_does_not_leave_files(env: Env) -> None:
    env.transcriber.limit = 4
    r = await _voice(env)
    assert r.status_code == 422 and r.json()["error"] == "audio_demasiado_grande"
    assert not (env.root / EPH).exists()


async def test_voice_with_transcription_disabled_does_not_leave_files(
    env: Env,
) -> None:
    for agent in env.app.state.ephemerals._agents.values():
        agent.transcribe_audio = None
    r = await _voice(env)
    assert r.status_code == 422 and r.json()["error"] == "voz_deshabilitada"
    assert not (env.root / EPH).exists()


async def test_failure_to_midway_several_files_deletes_that_request(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    # un fichero de una petición anterior del mismo chat se conserva
    await env.multipart_turn([("files[]", ("previo.txt", b"p", "text/plain"))])
    previous = {p.name for p in (env.root / EPH).iterdir()}

    original = EphemeralStore.save
    calls = 0

    async def half_done(self: EphemeralStore, **kw: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ErrorApi(500, "adjunto_no_guardado", "No se pudo guardar el adjunto.")
        return await original(self, **kw)

    monkeypatch.setattr(EphemeralStore, "save", half_done)
    r = await env.multipart_turn(
        [
            ("files[]", ("a.txt", b"uno", "text/plain")),
            ("files[]", ("b.txt", b"dos", "text/plain")),
        ]
    )
    assert r.status_code == 500
    assert {p.name for p in (env.root / EPH).iterdir()} == previous


async def test_dir_new_request_failed_deletes_whole(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = EphemeralStore.save
    calls = 0

    async def half_done(self: EphemeralStore, **kw: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ErrorApi(500, "adjunto_no_guardado", "No se pudo guardar el adjunto.")
        return await original(self, **kw)

    monkeypatch.setattr(EphemeralStore, "save", half_done)
    r = await env.multipart_turn(
        [
            ("files[]", ("a.txt", b"uno", "text/plain")),
            ("files[]", ("b.txt", b"dos", "text/plain")),
        ]
    )
    assert r.status_code == 500
    assert not (env.root / EPH).exists()


# --- symlink en el camino -------------------------------------------------------------


def _linked_gateway(env: Env, tmp_path: Path) -> Path:
    outside = tmp_path / "afuera"
    victim = outside / "efimeras" / EPH
    victim.mkdir(parents=True)
    (victim / ".dueno").write_text("marta")
    (victim / "valioso.txt").write_text("no me borres")
    (env.workspace / "gateway").symlink_to(outside, target_is_directory=True)
    return victim


async def test_delete_with_gateway_symlink_does_not_delete_target(env: Env, tmp_path: Path) -> None:
    victim = _linked_gateway(env, tmp_path)
    r = await env.http.delete(f"/v1/ephemeral/{EPH}", headers=env.headers)
    assert r.status_code == 404
    assert (victim / "valioso.txt").read_text() == "no me borres"


async def test_sweep_with_gateway_symlink_does_not_delete_target(env: Env, tmp_path: Path) -> None:
    victim = _linked_gateway(env, tmp_path)
    os.utime(victim, (0, 0))
    deleted_items = await EphemeralStore().sweep([str(env.workspace)], ttl_hours=24)
    assert deleted_items == 0
    assert (victim / "valioso.txt").is_file()


async def test_upload_with_gateway_symlink_rejected_without_write(env: Env, tmp_path: Path) -> None:
    victim = _linked_gateway(env, tmp_path)
    r = await env.multipart_turn([("files[]", ("a.txt", b"uno", "text/plain"))])
    assert r.status_code == 422
    assert sorted(p.name for p in victim.iterdir()) == [".dueno", "valioso.txt"]


# --- nombre en disco acotado ----------------------------------------------------------


async def test_name_in_disk_does_not_pass_200_bytes(env: Env) -> None:
    name = "ñ" * 120 + ".pdf"
    r = await env.multipart_turn([("files[]", (name, b"%PDF", "application/pdf"))])
    assert r.status_code == 200
    saved = [p for p in (env.root / EPH).iterdir() if not p.name.startswith(".")]
    assert len(saved) == 1
    assert len(saved[0].name.encode("utf-8")) <= 200
    assert saved[0].name.endswith(".pdf")
    assert saved[0].read_bytes() == b"%PDF"


async def test_failure_turn_logs_only_class_to_info_and_trace_to_debug(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    env.run_agent.error = RuntimeError("texto-del-provider-con-contenido")

    caplog.set_level(logging.INFO)
    await env.turn()
    info = "\n".join(r.getMessage() + (r.exc_text or "") for r in caplog.records)
    assert "RuntimeError" in info
    assert "texto-del-provider" not in info
    assert all(r.exc_info is None for r in caplog.records if r.levelno >= logging.INFO)

    caplog.clear()
    caplog.set_level(logging.DEBUG)
    await env.turn()
    assert any(
        r.exc_info is not None and "texto-del-provider" in str(r.exc_info[1])
        for r in caplog.records
        if r.levelno == logging.DEBUG
    )


# --- las rutas del servidor no salen hacia la app -----------------------------------


def _attachment_on_disk(env: Env) -> Path:
    (path,) = [p for p in (env.root / EPH).iterdir() if not p.name.startswith(".")]
    return path


async def test_final_and_intermediates_no_carry_path_attachment_ephemeral(
    env: Env,
) -> None:
    async def steps(sink: Any) -> None:
        await sink.emit(f"leyendo {_attachment_on_disk(env)}")

    env.run_agent.steps = steps
    env.run_agent.response = "ya lo leí"
    r = await env.multipart_turn(
        [("files[]", ("informe.pdf", b"%PDF-1.4", "application/pdf"))], texto="leelo"
    )

    path = _attachment_on_disk(env)
    ref = f"file:{path.name}"
    assert str(path) not in r.text
    events = sse(r.text)
    assert [p["text"] for t, p in events if t == "turn.intermediate"] == [f"leyendo {ref}"]
    final = events[-1][1]
    # el kernel devuelve el mensaje del usuario (con la ruta real) entre los nuevos
    assert final["mensajes_nuevos"][0]["content"] == (
        f"@file informe.pdf (application/pdf) at {ref}\n@caption: leelo"
    )
    # lo que ve el agente sigue siendo la ruta real
    assert str(path) in env.run_agent.calls[0]["user_input"]


async def test_no_unincorporated_ephemeral_does_not_carry_path(env: Env) -> None:
    env.run_agent.wait = asyncio.Event()
    env.run_agent.error = RuntimeError("boom")
    first = asyncio.create_task(env.turn(texto="primero"))
    await asyncio.wait_for(env.run_agent.has_started.wait(), 2)
    ack = await env.multipart_turn(
        [("files[]", ("informe.pdf", b"%PDF-1.4", "application/pdf"))], texto="tomá"
    )
    assert kinds(ack.text) == ["inflight.ack"]

    env.run_agent.wait.set()
    r = await first

    path = _attachment_on_disk(env)
    failure = sse(r.text)[-1][1]
    assert str(path) not in r.text
    assert failure["no_incorporados"] == (
        f"@file informe.pdf (application/pdf) at file:{path.name}\n@caption: tomá"
    )


async def test_ephemeral_without_attachments_exits_anyway_that_before(env: Env) -> None:
    env.run_agent.response = "mirá /tmp/algo.txt"
    r = await env.turn(texto="hola /tmp/otro.txt")

    final = sse(r.text)[-1][1]
    assert final["respuesta"] == "mirá /tmp/algo.txt"
    assert final["mensajes_nuevos"][0]["content"] == "hola /tmp/otro.txt"


# --- dispositivos del turno --------------------------------------------------------------


async def test_an_ephemeral_turn_uses_the_device_that_writes_and_the_ones_in_the_body(
    env: Env,
) -> None:
    from inaki.channels.gateway.turn_devices import DevicesInUse, SqliteChatDevices, TurnDevices
    from inaki.shared.channel_context import TurnScope
    from tests.channels.gateway.device_kit import Phone

    hub = env.app.state.hub
    _all = [Phone(hub, "marta", d) for d in ("dev-m", "movil", "otro")]
    devices = TurnDevices(SqliteChatDevices(env.app.state.sessions), hub)
    seen: list[DevicesInUse] = []
    original = env.run_agent.execute_injected

    async def spy(**kw: Any) -> InjectedTurn:
        seen.append(await devices.in_use(TurnScope(kw["channel"], kw["chat_id"]), "marta"))
        return await original(**kw)

    env.run_agent.execute_injected = spy  # type: ignore[method-assign]

    assert (await env.turn()).status_code == 200
    assert (await env.turn(device_ids=["movil"])).status_code == 200

    assert seen == [
        DevicesInUse(("dev-m",), "dev-m"),
        DevicesInUse(("dev-m", "movil"), "dev-m"),
    ]


@pytest.mark.parametrize("value", ["movil", [1], ["x"] * 21])
async def test_bad_device_ids_of_an_ephemeral_turn_are_422(env: Env, value: object) -> None:
    r = await env.turn(device_ids=value)
    assert (r.status_code, r.json()["error"]) == (422, "solicitud_invalida")
