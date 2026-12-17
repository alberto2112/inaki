"""Entorno compartido de los tests de borrar sesión y de títulos automáticos.

App real sobre un ``gateway.db`` y un ``history.db`` reales en ``tmp_path``; los agentes son
falsos (``run_agent``, ``consolidate_memory`` y ``llm`` con guion).
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from inaki.agents.scope_registry import InMemoryScopeRegistryAdapter
from inaki.channels.gateway.app import create_app
from inaki.channels.gateway.store import SqliteDevices
from inaki.kernel.conversation_history import ConversationHistory
from inaki.kernel.domain.identity import UserRole, ResolvedUser
from inaki.kernel.domain.llm_response import LLMResponse
from inaki.memory.adapters.sqlite_history_store import HistoryStoreSettings, SQLiteHistoryStore
from inaki.shared.identity import IdentityScope
from inaki.shared.message import Message, Role
from tests.channels.gateway.conftest import fake_agent, link_async
from tests.conftest import FakeIdentityGate

MARTA = ResolvedUser(user_id="marta", name="Marta", role=UserRole.OPERATOR, agents=None)
LUIS = ResolvedUser(user_id="luis", name="Luis", role=UserRole.GUEST, agents=("dev",))


class FakeRunAgent:
    """``run_agent`` mínimo: responde, escribe la respuesta en el historial y puede retenerse."""

    def __init__(self, history: SQLiteHistoryStore, response: str = "hola humano") -> None:
        self.history = history
        self.response = response
        self.wait: asyncio.Event | None = None
        self.has_started = asyncio.Event()

    async def execute(self, **kw: Any) -> str:
        self.has_started.set()
        # Como el kernel: el mensaje del usuario entra al historial al empezar el turno.
        await self.history.append(
            "dev",
            Message(role=Role.USER, content=kw["user_input"] or ""),
            channel=kw["channel"],
            chat_id=kw["chat_id"],
        )
        if self.wait is not None:
            await self.wait.wait()
        await self.history.append(
            "dev",
            Message(role=Role.ASSISTANT, content=self.response),
            channel=kw["channel"],
            chat_id=kw["chat_id"],
        )
        return self.response


class ReleasingRegistry(InMemoryScopeRegistryAdapter):
    """Registro de scopes cuyo ``request_cancel`` también suelta el turno retenido."""

    def __init__(self, run_agent: FakeRunAgent) -> None:
        super().__init__()
        self._run_agent = run_agent
        self.cancelled: list[tuple[str, str, str]] = []
        self.releases = True

    async def request_cancel(self, scope: tuple[str, str, str]) -> bool:
        self.cancelled.append(scope)
        result = await super().request_cancel(scope)
        if self.releases and self._run_agent.wait is not None:
            self._run_agent.wait.set()
        return result


class FakeConsolidator:
    """``ConsolidateMemoryUseCase``: ``pendientes`` configurable y ``execute`` registrado."""

    def __init__(self) -> None:
        self.pending_count = 0
        self.error: BaseException | None = None
        self.queried: list[IdentityScope] = []
        self.consolidated: list[IdentityScope | None] = []

    async def pending(self, conversation: IdentityScope) -> int:
        self.queried.append(conversation)
        return self.pending_count

    async def execute(self, conversation: IdentityScope | None = None) -> str:
        self.consolidated.append(conversation)
        if self.error is not None:
            raise self.error
        self.pending_count = 0
        return "ok"


class FakeLLM:
    """``ILLMProvider.complete`` con guion: devuelve ``texto`` o lanza ``error``."""

    def __init__(self, text: str = "Receta de tortilla") -> None:
        self.text = text
        self.error: BaseException | None = None
        self.door: asyncio.Event | None = None
        self.calls: list[dict[str, Any]] = []

    async def complete(
        self, messages: list[Message], system_prompt: str, tools: list[dict] | None = None
    ) -> LLMResponse:
        self.calls.append({"messages": messages, "system_prompt": system_prompt, "tools": tools})
        if self.door is not None:
            await self.door.wait()
        if self.error is not None:
            raise self.error
        return LLMResponse(text_blocks=[self.text])


@dataclass
class Env:
    app: Any
    http: httpx.AsyncClient
    history: SQLiteHistoryStore
    registry: ReleasingRegistry
    run_agent: FakeRunAgent
    consolidator: FakeConsolidator
    llm: FakeLLM
    headers: dict[str, str]
    headers_luis: dict[str, str]
    workspace: Path
    db_gateway: Path
    db_history: Path
    events: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    async def create_session(self, headers: dict[str, str] | None = None) -> str:
        r = await self.http.post(
            "/v1/sessions", json={"agent_id": "dev"}, headers=headers or self.headers
        )
        assert r.status_code == 201, r.text
        return str(r.json()["sesion"]["session_id"])

    async def send(self, session_id: str, text: str = "hola") -> httpx.Response:
        return await self.http.post(
            f"/v1/sessions/{session_id}/messages", json={"texto": text}, headers=self.headers
        )

    async def delete(
        self, session_id: str, consolidate: str | None = None, headers: dict[str, str] | None = None
    ) -> httpx.Response:
        params = {"consolidar": consolidate} if consolidate else None
        return await self.http.delete(
            f"/v1/sessions/{session_id}", params=params, headers=headers or self.headers
        )

    async def wait_for(self) -> None:
        await self.app.state.turns.wait_for()

    def kinds(self) -> list[str]:
        return [t for t, _ in self.events]

    def query(self, db: Path, sql: str, *params: object) -> list[tuple]:
        with sqlite3.connect(db) as with_:
            return with_.execute(sql, params).fetchall()

    def history_rows(self, session_id: str) -> int:
        try:
            return int(
                self.query(
                    self.db_history, "SELECT COUNT(*) FROM history WHERE chat_id = ?", session_id
                )[0][0]
            )
        except sqlite3.OperationalError:
            return 0  # la tabla se crea con la primera escritura: sin ella, no hay filas


@asynccontextmanager
async def build(
    tmp_path: Path,
    gate: FakeIdentityGate,
    *,
    delete_wait: float = 5.0,
    with_llm: bool = True,
    tools: object | None = None,
    schedule_task: object | None = None,
    manual_task_runner: object | None = None,
    reloader: object | None = None,
) -> AsyncIterator[Env]:
    db_history = tmp_path / "history.db"
    history = SQLiteHistoryStore(HistoryStoreSettings(db_filename=str(db_history)))
    run_agent = FakeRunAgent(history)
    registry = ReleasingRegistry(run_agent)
    consolidator = FakeConsolidator()
    llm = FakeLLM()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    store = SqliteDevices(tmp_path / "gateway.db")
    agents = {
        aid: fake_agent(
            aid,
            history,
            run_agent=run_agent,
            scope_registry=registry,
            history=ConversationHistory(history, aid),
            workspace=workspace,
            consolidate_memory=consolidator,
            llm=llm if with_llm else None,
            tools=tools,
            schedule_task=schedule_task,
            manual_task_runner=manual_task_runner,
        )
        for aid in ("dev", "ana")
    }
    app = create_app(
        store=store,
        identity_gate=gate,
        agents=agents,  # type: ignore[arg-type]
        rate_limit_per_minute=10000,
        delete_wait=delete_wait,
        reloader=reloader,  # type: ignore[arg-type]
    )
    events: list[tuple[str, dict[str, Any]]] = []
    hub = app.state.hub
    original = hub.publish

    async def spy_on(user_id: str, kind: str, payload: dict[str, Any], durable: bool = False):
        events.append((kind, payload))
        return await original(user_id, kind, payload, durable)

    hub.publish = spy_on
    headers = await link_async(store, gate, MARTA, "dev-m", "tok-marta")
    headers_luis = await link_async(store, gate, LUIS, "dev-l", "tok-luis")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gateway"
    ) as http:
        yield Env(
            app,
            http,
            history,
            registry,
            run_agent,
            consolidator,
            llm,
            headers,
            headers_luis,
            workspace,
            tmp_path / "gateway.db",
            db_history,
            events,
        )
        await app.state.turns.drain(1.0)
