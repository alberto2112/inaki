"""Entorno compartido de los tests de borrar sesión y de títulos automáticos.

App real sobre un ``android.db`` y un ``history.db`` reales en ``tmp_path``; los agentes son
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
from inaki.channels.android.app import create_app
from inaki.channels.android.store import SqliteDispositivos
from inaki.kernel.conversation_history import ConversationHistory
from inaki.kernel.domain.identity import Rol, UsuarioResuelto
from inaki.kernel.domain.llm_response import LLMResponse
from inaki.memory.adapters.sqlite_history_store import HistoryStoreSettings, SQLiteHistoryStore
from inaki.shared.identity import IdentityScope
from inaki.shared.message import Message, Role
from tests.channels.android.conftest import agente_falso, vincular_async
from tests.conftest import FakeIdentityGate

MARTA = UsuarioResuelto(usuario_id="marta", nombre="Marta", rol=Rol.OPERADOR, agentes=None)
LUIS = UsuarioResuelto(usuario_id="luis", nombre="Luis", rol=Rol.INVITADO, agentes=("dev",))


class RunAgentFalso:
    """``run_agent`` mínimo: responde, escribe la respuesta en el historial y puede retenerse."""

    def __init__(self, historial: SQLiteHistoryStore, respuesta: str = "hola humano") -> None:
        self.historial = historial
        self.respuesta = respuesta
        self.espera: asyncio.Event | None = None
        self.arranco = asyncio.Event()

    async def execute(self, **kw: Any) -> str:
        self.arranco.set()
        # Como el kernel: el mensaje del usuario entra al historial al empezar el turno.
        await self.historial.append(
            "dev",
            Message(role=Role.USER, content=kw["user_input"] or ""),
            channel=kw["channel"],
            chat_id=kw["chat_id"],
        )
        if self.espera is not None:
            await self.espera.wait()
        await self.historial.append(
            "dev",
            Message(role=Role.ASSISTANT, content=self.respuesta),
            channel=kw["channel"],
            chat_id=kw["chat_id"],
        )
        return self.respuesta


class RegistroQueLibera(InMemoryScopeRegistryAdapter):
    """Registro de scopes cuyo ``request_cancel`` también suelta el turno retenido."""

    def __init__(self, run_agent: RunAgentFalso) -> None:
        super().__init__()
        self._run_agent = run_agent
        self.cancelados: list[tuple[str, str, str]] = []
        self.libera = True

    async def request_cancel(self, scope: tuple[str, str, str]) -> bool:
        self.cancelados.append(scope)
        resultado = await super().request_cancel(scope)
        if self.libera and self._run_agent.espera is not None:
            self._run_agent.espera.set()
        return resultado


class ConsolidadorFalso:
    """``ConsolidateMemoryUseCase``: ``pendientes`` configurable y ``execute`` registrado."""

    def __init__(self) -> None:
        self.n_pendientes = 0
        self.error: BaseException | None = None
        self.consultados: list[IdentityScope] = []
        self.consolidados: list[IdentityScope | None] = []

    async def pendientes(self, conversacion: IdentityScope) -> int:
        self.consultados.append(conversacion)
        return self.n_pendientes

    async def execute(self, conversacion: IdentityScope | None = None) -> str:
        self.consolidados.append(conversacion)
        if self.error is not None:
            raise self.error
        self.n_pendientes = 0
        return "ok"


class LLMFalso:
    """``ILLMProvider.complete`` con guion: devuelve ``texto`` o lanza ``error``."""

    def __init__(self, texto: str = "Receta de tortilla") -> None:
        self.texto = texto
        self.error: BaseException | None = None
        self.puerta: asyncio.Event | None = None
        self.llamadas: list[dict[str, Any]] = []

    async def complete(
        self, messages: list[Message], system_prompt: str, tools: list[dict] | None = None
    ) -> LLMResponse:
        self.llamadas.append({"messages": messages, "system_prompt": system_prompt, "tools": tools})
        if self.puerta is not None:
            await self.puerta.wait()
        if self.error is not None:
            raise self.error
        return LLMResponse(text_blocks=[self.texto])


@dataclass
class Entorno:
    app: Any
    http: httpx.AsyncClient
    historial: SQLiteHistoryStore
    registro: RegistroQueLibera
    run_agent: RunAgentFalso
    consolidador: ConsolidadorFalso
    llm: LLMFalso
    headers: dict[str, str]
    headers_luis: dict[str, str]
    workspace: Path
    db_android: Path
    db_history: Path
    eventos: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    async def crear_sesion(self, headers: dict[str, str] | None = None) -> str:
        r = await self.http.post(
            "/v1/sessions", json={"agent_id": "dev"}, headers=headers or self.headers
        )
        assert r.status_code == 201, r.text
        return str(r.json()["sesion"]["session_id"])

    async def enviar(self, session_id: str, texto: str = "hola") -> httpx.Response:
        return await self.http.post(
            f"/v1/sessions/{session_id}/messages", json={"texto": texto}, headers=self.headers
        )

    async def borrar(
        self, session_id: str, consolidar: str | None = None, headers: dict[str, str] | None = None
    ) -> httpx.Response:
        params = {"consolidar": consolidar} if consolidar else None
        return await self.http.delete(
            f"/v1/sessions/{session_id}", params=params, headers=headers or self.headers
        )

    async def esperar(self) -> None:
        await self.app.state.turnos.esperar()

    def tipos(self) -> list[str]:
        return [t for t, _ in self.eventos]

    def consulta(self, db: Path, sql: str, *params: object) -> list[tuple]:
        with sqlite3.connect(db) as con:
            return con.execute(sql, params).fetchall()

    def filas_historial(self, session_id: str) -> int:
        try:
            return int(
                self.consulta(
                    self.db_history, "SELECT COUNT(*) FROM history WHERE chat_id = ?", session_id
                )[0][0]
            )
        except sqlite3.OperationalError:
            return 0  # la tabla se crea con la primera escritura: sin ella, no hay filas


@asynccontextmanager
async def construir(
    tmp_path: Path,
    gate: FakeIdentityGate,
    *,
    espera_borrado: float = 5.0,
    con_llm: bool = True,
) -> AsyncIterator[Entorno]:
    db_history = tmp_path / "history.db"
    historial = SQLiteHistoryStore(HistoryStoreSettings(db_filename=str(db_history)))
    run_agent = RunAgentFalso(historial)
    registro = RegistroQueLibera(run_agent)
    consolidador = ConsolidadorFalso()
    llm = LLMFalso()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    store = SqliteDispositivos(tmp_path / "android.db")
    agentes = {
        aid: agente_falso(
            aid,
            historial,
            run_agent=run_agent,
            scope_registry=registro,
            history=ConversationHistory(historial, aid),
            workspace=workspace,
            consolidate_memory=consolidador,
            llm=llm if con_llm else None,
        )
        for aid in ("dev", "ana")
    }
    app = create_app(
        store=store,
        identity_gate=gate,
        agentes=agentes,  # type: ignore[arg-type]
        rate_limit_per_minute=10000,
        espera_borrado=espera_borrado,
    )
    eventos: list[tuple[str, dict[str, Any]]] = []
    hub = app.state.hub
    original = hub.publicar

    async def espiar(usuario_id: str, tipo: str, payload: dict[str, Any], durable: bool = False):
        eventos.append((tipo, payload))
        return await original(usuario_id, tipo, payload, durable)

    hub.publicar = espiar
    headers = await vincular_async(store, gate, MARTA, "dev-m", "tok-marta")
    headers_luis = await vincular_async(store, gate, LUIS, "dev-l", "tok-luis")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://android"
    ) as http:
        yield Entorno(
            app,
            http,
            historial,
            registro,
            run_agent,
            consolidador,
            llm,
            headers,
            headers_luis,
            workspace,
            tmp_path / "android.db",
            db_history,
            eventos,
        )
        await app.state.turnos.drenar(1.0)
