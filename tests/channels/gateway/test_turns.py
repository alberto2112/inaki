"""Turno persistente del canal gateway: ``POST /v1/sessions/{id}/messages`` y ``/cancel``.

La app recibe ``202`` al instante y el resultado por SSE. Se prueba con la app real, un
``run_agent`` falso (que lleva el guion del turno) y el ``SQLiteHistoryStore`` y el registro
de scopes de verdad.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

from inaki.agents.scope_registry import InMemoryScopeRegistryAdapter
from inaki.channels.gateway.app import create_app
from inaki.channels.gateway.sessions import Session
from inaki.channels.gateway.store import SqliteDevices
from inaki.kernel.conversation_history import ConversationHistory
from inaki.kernel.domain.identity import UserRole, ResolvedUser
from inaki.kernel.turn_dispatch import INFLIGHT_ACK
from inaki.memory.adapters.sqlite_history_store import SQLiteHistoryStore
from inaki.shared.identity import IdentityScope
from inaki.shared.message import Message, Role
from tests.channels.gateway.conftest import fake_agent, link_async
from tests.conftest import FakeIdentityGate


class FakeRunAgent:
    """``run_agent`` con guion: ``pasos(sink)`` corre dentro del turno, ``espera`` lo retiene."""

    def __init__(
        self,
        response: str = "hola humano",
        *,
        steps: Callable[[Any], Awaitable[None]] | None = None,
        error: BaseException | None = None,
        history: SQLiteHistoryStore | None = None,
    ) -> None:
        self.response = response
        self.steps = steps
        self.error = error
        self.history = history
        self.wait: asyncio.Event | None = None
        self.has_started = asyncio.Event()
        self.calls: list[dict[str, Any]] = []

    async def execute(self, **kw: Any) -> str:
        self.calls.append(kw)
        self.has_started.set()
        sink = kw["intermediate_sink"]
        if self.steps is not None:
            await self.steps(sink)
        if self.wait is not None:
            await self.wait.wait()
        if self.error is not None:
            raise self.error
        if self.history is not None:
            await self.history.append(
                "dev",
                Message(role=Role.ASSISTANT, content=self.response),
                channel=kw["channel"],
                chat_id=kw["chat_id"],
            )
        return self.response


class SpyRegistry(InMemoryScopeRegistryAdapter):
    def __init__(self) -> None:
        super().__init__()
        self.cancelled: list[tuple[str, str, str]] = []

    async def request_cancel(self, scope: tuple[str, str, str]) -> bool:
        self.cancelled.append(scope)
        return await super().request_cancel(scope)


@dataclass
class Env:
    app: Any
    http: httpx.AsyncClient
    store: SqliteDevices
    gate: FakeIdentityGate
    history: SQLiteHistoryStore
    registry: SpyRegistry
    run_agent: FakeRunAgent
    events: list[tuple[str, dict[str, Any]]]
    headers: dict[str, str]

    async def create_session(self, agent_id: str = "dev") -> str:
        r = await self.http.post("/v1/sessions", json={"agent_id": agent_id}, headers=self.headers)
        assert r.status_code == 201, r.text
        return str(r.json()["sesion"]["session_id"])

    async def send(self, session_id: str, text: str = "hola") -> httpx.Response:
        return await self.http.post(
            f"/v1/sessions/{session_id}/messages", json={"texto": text}, headers=self.headers
        )

    async def wait_for(self) -> None:
        await self.app.state.turns.wait_for()

    def kinds(self) -> list[str]:
        return [t for t, _ in self.events]

    def payloads(self, kind: str) -> list[dict[str, Any]]:
        return [p for t, p in self.events if t == kind]


MARTA = ResolvedUser(user_id="marta", name="Marta", role=UserRole.OPERATOR, agents=None)


@pytest.fixture
def run_agent(history: SQLiteHistoryStore) -> FakeRunAgent:
    return FakeRunAgent(history=history)


@pytest.fixture
async def env(
    tmp_path: Path,
    run_agent: FakeRunAgent,
    fake_identity_gate: FakeIdentityGate,
    history: SQLiteHistoryStore,
) -> AsyncIterator[Env]:
    registry = SpyRegistry()
    store = SqliteDevices(tmp_path / "gateway.db")
    agents = {
        aid: fake_agent(
            aid,
            history,
            run_agent=run_agent,
            scope_registry=registry,
            history=ConversationHistory(history, aid),
        )
        for aid in ("dev", "ana")
    }
    app = create_app(
        store=store,
        identity_gate=fake_identity_gate,
        agents=agents,  # type: ignore[arg-type]
        rate_limit_per_minute=10000,
    )
    # Espía del hub: guarda lo publicado (durable o no) en orden, sin cambiar su efecto.
    events: list[tuple[str, dict[str, Any]]] = []
    hub = app.state.hub
    original = hub.publish

    async def spy_on(user_id: str, kind: str, payload: dict[str, Any], durable: bool = False):
        events.append((kind, payload))
        return await original(user_id, kind, payload, durable)

    hub.publish = spy_on
    headers = await link_async(store, fake_identity_gate, MARTA, "dev-m", "tok-marta")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gateway"
    ) as http:
        yield Env(
            app, http, store, fake_identity_gate, history, registry, run_agent, events, headers
        )
        await app.state.turns.drain(1.0)


# --- 202 y orden de eventos ----------------------------------------------------------


async def test_post_returns_202_started_and_result_arrives_via_events(
    env: Env,
) -> None:
    async def steps(sink: Any) -> None:
        await sink.thinking()
        await sink.tool_started("web_search")
        await sink.tool_finished("web_search", True)
        await sink.emit("voy a buscar")

    env.run_agent.steps = steps
    sid = await env.create_session()
    env.events.clear()

    r = await env.send(sid, "qué hora es")
    assert r.status_code == 202
    assert r.json() == {"estado": "iniciado"}
    await env.wait_for()

    assert env.kinds() == [
        "message.created",
        "session.updated",
        "turn.started",
        "turn.thinking",
        "tool.started",
        "tool.finished",
        "turn.intermediate",
        "message.created",
        "session.updated",
        "turn.finished",
    ]
    user, assistant = env.payloads("message.created")
    assert user["session_id"] == sid
    assert user["message"]["role"] == "user"
    assert user["message"]["content"] == "qué hora es"
    assert assistant["message"]["role"] == "assistant"
    assert assistant["message"]["content"] == "hola humano"
    assert env.payloads("turn.started") == [{"session_id": sid}]
    assert env.payloads("tool.started") == [{"session_id": sid, "name": "web_search"}]
    assert env.payloads("tool.finished") == [{"session_id": sid, "name": "web_search", "ok": True}]
    assert env.payloads("turn.intermediate") == [{"session_id": sid, "text": "voy a buscar"}]
    assert env.payloads("turn.finished") == [{"session_id": sid}]


async def test_assistant_message_announces_session_with_date_and_unread(env: Env) -> None:
    """La lista de la app sube la sesión, la pone en negrita y cuenta sin ``GET /v1/sessions``."""
    sid = await env.create_session()
    before = await env.app.state.sessions.get("marta", sid)
    await env.send(sid)
    await env.wait_for()

    after = await env.app.state.sessions.get("marta", sid)
    *_, last = env.payloads("session.updated")
    assert last["session"]["session_id"] == sid
    assert last["session"]["actualizada"] == after.updated.isoformat()
    assert after.updated > before.updated
    assert last["session"]["no_leidos"] == 2  # el del usuario y la respuesta, sin leer


async def test_assistant_message_carries_its_row_id(env: Env) -> None:
    sid = await env.create_session()
    await env.send(sid)
    await env.wait_for()

    page = await env.history.load_page("dev", "gateway", sid, None, 10)
    row_id, _ = page[0]
    assistant = env.payloads("message.created")[-1]["message"]
    assert assistant["id"] == row_id
    assert assistant["timestamp"]


async def test_turn_durables_end_up_in_events_table(env: Env) -> None:
    sid = await env.create_session()
    await env.send(sid)
    await env.wait_for()

    saved = await env.app.state.sessions.events_since("marta", 0)
    assert [e.kind for e in saved] == [
        "session.created",
        "message.created",
        "session.updated",
        "message.created",
        "session.updated",
        "turn.finished",
    ]


async def test_execute_receives_identity_operator_and_reply_to(env: Env) -> None:
    sid = await env.create_session()
    await env.send(sid, "recordame algo")
    await env.wait_for()

    (kw,) = env.run_agent.calls
    assert kw["user_input"] == "recordame algo"
    assert kw["channel"] == "gateway"
    assert kw["chat_id"] == sid
    assert kw["identity"] == IdentityScope("user", "marta")
    assert kw["is_operator"] is True
    assert kw["intermediate_sink"] is not None
    ctx = kw["ctx"]
    assert ctx.channel_type == "gateway"
    assert ctx.user_id == "marta"
    assert ctx.chat_id == sid
    assert ctx.reply_to == f"marta/{sid}"
    assert ctx.ephemeral is False
    assert ctx.sender_name == "Marta"
    assert ctx.routing_key == f"gateway:marta/{sid}"


async def test_guest_is_not_operator(env: Env) -> None:
    luis = ResolvedUser(user_id="luis", name="Luis", role=UserRole.GUEST, agents=("dev",))
    h = await link_async(env.store, env.gate, luis, "dev-l", "tok-luis")
    r = await env.http.post("/v1/sessions", json={"agent_id": "dev"}, headers=h)
    sid = r.json()["sesion"]["session_id"]

    r = await env.http.post(f"/v1/sessions/{sid}/messages", json={"texto": "hola"}, headers=h)
    assert r.status_code == 202
    await env.wait_for()

    assert env.run_agent.calls[0]["is_operator"] is False
    assert env.run_agent.calls[0]["identity"] == IdentityScope("user", "luis")


async def test_turn_updates_the_session(env: Env) -> None:
    sid = await env.create_session()
    before = await env.app.state.sessions.get("marta", sid)
    await asyncio.sleep(0.01)
    await env.send(sid)
    await env.wait_for()

    after = await env.app.state.sessions.get("marta", sid)
    assert isinstance(before, Session) and isinstance(after, Session)
    assert after.updated > before.updated


# --- scope ocupado: encolado ---------------------------------------------------------


async def test_with_busy_scope_it_is_persisted_and_replied_queued(
    env: Env,
) -> None:
    sid = await env.create_session()
    assert await env.registry.try_mark_busy(("dev", "gateway", sid))
    env.events.clear()

    r = await env.send(sid, "agregá también esto")
    await env.wait_for()

    assert r.status_code == 202
    assert r.json() == {"estado": "encolado"}
    assert env.run_agent.calls == []
    assert env.kinds() == ["message.created", "session.updated", "inflight.ack"]
    assert env.payloads("inflight.ack") == [{"session_id": sid}]
    # El mensaje no se perdió: quedó en el historial para que el loop vivo lo drene.
    page = await env.history.load_page("dev", "gateway", sid, None, 10)
    assert [(m.role, m.content) for _, m in page] == [(Role.USER, "agregá también esto")]
    assert INFLIGHT_ACK  # el ACK compartido existe; el canal manda el evento, no el texto


# --- fallos --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (RuntimeError("clave-secreta-123"), "exception"),
        (TimeoutError(), "timeout"),
    ],
)
async def test_failed_turn_publishes_classified_turn_failed_without_exception_text(
    env: Env, error: BaseException, kind: str
) -> None:
    env.run_agent.error = error
    sid = await env.create_session()
    env.events.clear()

    r = await env.send(sid)
    await env.wait_for()

    assert r.status_code == 202
    assert env.kinds() == ["message.created", "session.updated", "turn.started", "turn.failed"]
    assert env.payloads("turn.failed") == [{"session_id": sid, "error_clase": kind}]
    assert "clave-secreta-123" not in repr(env.events)
    # El scope quedó libre: el siguiente mensaje arranca otro turno, no se encola.
    assert await env.registry.try_mark_busy(("dev", "gateway", sid))


async def test_max_iterations_is_classified(env: Env) -> None:
    from inaki.shared.errors import ToolLoopMaxIterationsError

    env.run_agent.error = ToolLoopMaxIterationsError("tope")
    sid = await env.create_session()
    await env.send(sid)
    await env.wait_for()

    assert env.payloads("turn.failed")[0]["error_clase"] == "max_iterations"


# --- trabajando y cancelar -----------------------------------------------------------


async def test_working_is_true_during_turn_and_false_after(env: Env) -> None:
    env.run_agent.wait = asyncio.Event()
    sid = await env.create_session()

    await env.send(sid)
    await asyncio.wait_for(env.run_agent.has_started.wait(), 2)
    during = await env.http.get("/v1/sessions", headers=env.headers)
    row = next(s for s in during.json()["sesiones"] if s["session_id"] == sid)
    assert row["trabajando"] is True
    others = [s for s in during.json()["sesiones"] if s["session_id"] != sid]
    assert others and all(s["trabajando"] is False for s in others)

    env.run_agent.wait.set()
    await env.wait_for()
    after = await env.http.get("/v1/sessions", headers=env.headers)
    assert all(s["trabajando"] is False for s in after.json()["sesiones"])


async def test_queued_message_does_not_turn_off_working_of_live_turn(env: Env) -> None:
    env.run_agent.wait = asyncio.Event()
    sid = await env.create_session()
    turns = env.app.state.turns
    await env.send(sid, "a")
    await asyncio.wait_for(env.run_agent.has_started.wait(), 2)

    r = await env.send(sid, "b")
    assert r.json() == {"estado": "encolado"}
    await asyncio.sleep(0.05)  # la tarea del encolado ya terminó

    assert turns.working("dev", sid)
    env.run_agent.wait.set()
    await env.wait_for()
    assert not turns.working("dev", sid)


async def test_working_continues_for_new_turn_while_old_one_closes(
    env: Env,
) -> None:
    turns = env.app.state.turns
    original = turns._close_turn
    keep_going = asyncio.Event()

    async def slow(*args: Any, **kw: Any) -> None:
        await keep_going.wait()
        await original(*args, **kw)

    turns._close_turn = slow
    sid = await env.create_session()
    assert (await env.send(sid, "a")).json() == {"estado": "iniciado"}
    await asyncio.sleep(0.05)  # el viejo ya soltó el scope y está cerrando

    env.run_agent.wait = asyncio.Event()
    env.run_agent.has_started.clear()
    assert (await env.send(sid, "b")).json() == {"estado": "iniciado"}
    await asyncio.wait_for(env.run_agent.has_started.wait(), 2)
    keep_going.set()
    await asyncio.sleep(0.1)  # el viejo termina su cierre

    assert turns.working("dev", sid)
    env.run_agent.wait.set()
    await env.wait_for()
    assert not turns.working("dev", sid)


async def test_cancel_requests_cancellation_of_session_scope(env: Env) -> None:
    env.run_agent.wait = asyncio.Event()
    sid = await env.create_session()
    await env.send(sid)
    await asyncio.wait_for(env.run_agent.has_started.wait(), 2)

    r = await env.http.post(f"/v1/sessions/{sid}/cancel", headers=env.headers)

    assert r.status_code == 200
    assert r.json() == {"cancelado": True}
    assert env.registry.cancelled == [("dev", "gateway", sid)]
    env.run_agent.wait.set()
    await env.wait_for()


async def test_cancel_without_running_turn_is_false(env: Env) -> None:
    sid = await env.create_session()

    r = await env.http.post(f"/v1/sessions/{sid}/cancel", headers=env.headers)

    assert r.status_code == 200
    assert r.json() == {"cancelado": False}


# --- validación y aislamiento --------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [{"texto": ""}, {"texto": "   \n"}, {"texto": "x" * 20001}, {}, {"texto": 5}],
)
async def test_invalid_body_is_422(env: Env, body: dict[str, Any]) -> None:
    sid = await env.create_session()

    r = await env.http.post(f"/v1/sessions/{sid}/messages", json=body, headers=env.headers)

    assert r.status_code == 422
    assert r.json()["error"] == "solicitud_invalida"
    assert env.run_agent.calls == []


async def test_foreign_or_nonexistent_session_is_404(env: Env) -> None:
    luis = ResolvedUser(user_id="luis", name="Luis", role=UserRole.GUEST, agents=("dev",))
    h_luis = await link_async(env.store, env.gate, luis, "dev-l", "tok-luis")
    sid = await env.create_session()

    for target in (sid, "no-existe"):
        r = await env.http.post(
            f"/v1/sessions/{target}/messages", json={"texto": "hola"}, headers=h_luis
        )
        assert r.status_code == 404
        assert r.json()["error"] == "sesion_no_encontrada"
        r = await env.http.post(f"/v1/sessions/{target}/cancel", headers=h_luis)
        assert r.status_code == 404
    assert env.run_agent.calls == []


async def test_agent_user_no_longer_allowed_is_404(env: Env) -> None:
    luis = ResolvedUser(user_id="luis", name="Luis", role=UserRole.GUEST, agents=("dev",))
    h_luis = await link_async(env.store, env.gate, luis, "dev-l", "tok-luis")
    # Una sesión de Luis sobre "ana" (se la quitaron después de crearla).
    session = await env.app.state.sessions.create(
        "luis", "ana", "persistente", None, __import__("datetime").datetime.now()
    )

    r = await env.http.post(
        f"/v1/sessions/{session.session_id}/messages", json={"texto": "hola"}, headers=h_luis
    )

    assert r.status_code == 404
    assert r.json()["error"] == "agente_no_disponible"
    assert env.run_agent.calls == []


async def test_turn_routes_require_bearer(env: Env) -> None:
    sid = await env.create_session()
    assert (
        await env.http.post(f"/v1/sessions/{sid}/messages", json={"texto": "x"})
    ).status_code == 401
    assert (await env.http.post(f"/v1/sessions/{sid}/cancel")).status_code == 401


# --- drenaje en stop() ---------------------------------------------------------------


async def test_drain_waits_for_in_flight_turn_to_finish(env: Env) -> None:
    env.run_agent.wait = asyncio.Event()
    sid = await env.create_session()
    await env.send(sid)
    await asyncio.wait_for(env.run_agent.has_started.wait(), 2)

    asyncio.get_running_loop().call_later(0.05, env.run_agent.wait.set)
    await env.app.state.turns.drain(2.0)

    assert env.kinds()[-3:] == ["message.created", "session.updated", "turn.finished"]
    assert env.app.state.turns.working("dev", sid) is False


async def test_drain_cancels_turn_that_does_not_finish_in_time(env: Env) -> None:
    env.run_agent.wait = asyncio.Event()  # nunca se libera
    sid = await env.create_session()
    await env.send(sid)
    await asyncio.wait_for(env.run_agent.has_started.wait(), 2)

    await env.app.state.turns.drain(0.05)

    assert env.payloads("turn.failed") == [{"session_id": sid, "error_clase": "cancelado"}]
    assert env.app.state.turns.working("dev", sid) is False
    assert await env.registry.try_mark_busy(("dev", "gateway", sid))  # scope liberado


async def test_closed_manager_accepts_no_new_turns(env: Env) -> None:
    sid = await env.create_session()
    await env.app.state.turns.drain(0.1)

    r = await env.send(sid)

    assert r.status_code == 503
    assert r.json()["error"] == "servidor_reiniciando"
    assert env.run_agent.calls == []
