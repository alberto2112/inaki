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
from inaki.channels.gateway.sesiones import Sesion
from inaki.channels.gateway.store import SqliteDispositivos
from inaki.kernel.conversation_history import ConversationHistory
from inaki.kernel.domain.identity import Rol, UsuarioResuelto
from inaki.kernel.turn_dispatch import INFLIGHT_ACK
from inaki.memory.adapters.sqlite_history_store import SQLiteHistoryStore
from inaki.shared.identity import IdentityScope
from inaki.shared.message import Message, Role
from tests.channels.gateway.conftest import agente_falso, vincular_async
from tests.conftest import FakeIdentityGate


class RunAgentFalso:
    """``run_agent`` con guion: ``pasos(sink)`` corre dentro del turno, ``espera`` lo retiene."""

    def __init__(
        self,
        respuesta: str = "hola humano",
        *,
        pasos: Callable[[Any], Awaitable[None]] | None = None,
        error: BaseException | None = None,
        historial: SQLiteHistoryStore | None = None,
    ) -> None:
        self.respuesta = respuesta
        self.pasos = pasos
        self.error = error
        self.historial = historial
        self.espera: asyncio.Event | None = None
        self.arranco = asyncio.Event()
        self.llamadas: list[dict[str, Any]] = []

    async def execute(self, **kw: Any) -> str:
        self.llamadas.append(kw)
        self.arranco.set()
        sink = kw["intermediate_sink"]
        if self.pasos is not None:
            await self.pasos(sink)
        if self.espera is not None:
            await self.espera.wait()
        if self.error is not None:
            raise self.error
        if self.historial is not None:
            await self.historial.append(
                "dev",
                Message(role=Role.ASSISTANT, content=self.respuesta),
                channel=kw["channel"],
                chat_id=kw["chat_id"],
            )
        return self.respuesta


class RegistroEspia(InMemoryScopeRegistryAdapter):
    def __init__(self) -> None:
        super().__init__()
        self.cancelados: list[tuple[str, str, str]] = []

    async def request_cancel(self, scope: tuple[str, str, str]) -> bool:
        self.cancelados.append(scope)
        return await super().request_cancel(scope)


@dataclass
class Entorno:
    app: Any
    http: httpx.AsyncClient
    store: SqliteDispositivos
    gate: FakeIdentityGate
    historial: SQLiteHistoryStore
    registro: RegistroEspia
    run_agent: RunAgentFalso
    eventos: list[tuple[str, dict[str, Any]]]
    headers: dict[str, str]

    async def crear_sesion(self, agent_id: str = "dev") -> str:
        r = await self.http.post("/v1/sessions", json={"agent_id": agent_id}, headers=self.headers)
        assert r.status_code == 201, r.text
        return str(r.json()["sesion"]["session_id"])

    async def enviar(self, session_id: str, texto: str = "hola") -> httpx.Response:
        return await self.http.post(
            f"/v1/sessions/{session_id}/messages", json={"texto": texto}, headers=self.headers
        )

    async def esperar(self) -> None:
        await self.app.state.turnos.esperar()

    def tipos(self) -> list[str]:
        return [t for t, _ in self.eventos]

    def payloads(self, tipo: str) -> list[dict[str, Any]]:
        return [p for t, p in self.eventos if t == tipo]


MARTA = UsuarioResuelto(usuario_id="marta", nombre="Marta", rol=Rol.OPERADOR, agentes=None)


@pytest.fixture
def run_agent(historial: SQLiteHistoryStore) -> RunAgentFalso:
    return RunAgentFalso(historial=historial)


@pytest.fixture
async def entorno(
    tmp_path: Path,
    run_agent: RunAgentFalso,
    fake_identity_gate: FakeIdentityGate,
    historial: SQLiteHistoryStore,
) -> AsyncIterator[Entorno]:
    registro = RegistroEspia()
    store = SqliteDispositivos(tmp_path / "gateway.db")
    agentes = {
        aid: agente_falso(
            aid,
            historial,
            run_agent=run_agent,
            scope_registry=registro,
            history=ConversationHistory(historial, aid),
        )
        for aid in ("dev", "ana")
    }
    app = create_app(
        store=store,
        identity_gate=fake_identity_gate,
        agentes=agentes,  # type: ignore[arg-type]
        rate_limit_per_minute=10000,
    )
    # Espía del hub: guarda lo publicado (durable o no) en orden, sin cambiar su efecto.
    eventos: list[tuple[str, dict[str, Any]]] = []
    hub = app.state.hub
    original = hub.publicar

    async def espiar(usuario_id: str, tipo: str, payload: dict[str, Any], durable: bool = False):
        eventos.append((tipo, payload))
        return await original(usuario_id, tipo, payload, durable)

    hub.publicar = espiar
    headers = await vincular_async(store, fake_identity_gate, MARTA, "dev-m", "tok-marta")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gateway"
    ) as http:
        yield Entorno(
            app, http, store, fake_identity_gate, historial, registro, run_agent, eventos, headers
        )
        await app.state.turnos.drenar(1.0)


# --- 202 y orden de eventos ----------------------------------------------------------


async def test_post_devuelve_202_iniciado_y_el_resultado_llega_por_eventos(
    entorno: Entorno,
) -> None:
    async def pasos(sink: Any) -> None:
        await sink.thinking()
        await sink.tool_started("web_search")
        await sink.tool_finished("web_search", True)
        await sink.emit("voy a buscar")

    entorno.run_agent.pasos = pasos
    sid = await entorno.crear_sesion()
    entorno.eventos.clear()

    r = await entorno.enviar(sid, "qué hora es")
    assert r.status_code == 202
    assert r.json() == {"estado": "iniciado"}
    await entorno.esperar()

    assert entorno.tipos() == [
        "message.created",
        "turn.started",
        "turn.thinking",
        "tool.started",
        "tool.finished",
        "turn.intermediate",
        "message.created",
        "turn.finished",
    ]
    usuario, asistente = entorno.payloads("message.created")
    assert usuario["session_id"] == sid
    assert usuario["message"]["role"] == "user"
    assert usuario["message"]["content"] == "qué hora es"
    assert asistente["message"]["role"] == "assistant"
    assert asistente["message"]["content"] == "hola humano"
    assert entorno.payloads("turn.started") == [{"session_id": sid}]
    assert entorno.payloads("tool.started") == [{"session_id": sid, "name": "web_search"}]
    assert entorno.payloads("tool.finished") == [
        {"session_id": sid, "name": "web_search", "ok": True}
    ]
    assert entorno.payloads("turn.intermediate") == [{"session_id": sid, "text": "voy a buscar"}]
    assert entorno.payloads("turn.finished") == [{"session_id": sid}]


async def test_el_mensaje_del_asistente_lleva_el_id_de_su_fila(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()
    await entorno.enviar(sid)
    await entorno.esperar()

    pagina = await entorno.historial.load_page("dev", "gateway", sid, None, 10)
    id_fila, _ = pagina[0]
    asistente = entorno.payloads("message.created")[-1]["message"]
    assert asistente["id"] == id_fila
    assert asistente["timestamp"]


async def test_los_durables_del_turno_quedan_en_la_tabla_de_eventos(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()
    await entorno.enviar(sid)
    await entorno.esperar()

    guardados = await entorno.app.state.sesiones.eventos_desde("marta", 0)
    assert [e.tipo for e in guardados] == [
        "session.created",
        "message.created",
        "message.created",
        "turn.finished",
    ]


async def test_execute_recibe_identidad_operador_y_reply_to(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()
    await entorno.enviar(sid, "recordame algo")
    await entorno.esperar()

    (kw,) = entorno.run_agent.llamadas
    assert kw["user_input"] == "recordame algo"
    assert kw["channel"] == "gateway"
    assert kw["chat_id"] == sid
    assert kw["identidad"] == IdentityScope("user", "marta")
    assert kw["es_operador"] is True
    assert kw["intermediate_sink"] is not None
    ctx = kw["ctx"]
    assert ctx.channel_type == "gateway"
    assert ctx.user_id == "marta"
    assert ctx.chat_id == sid
    assert ctx.reply_to == f"marta/{sid}"
    assert ctx.sender_name == "Marta"
    assert ctx.routing_key == f"gateway:marta/{sid}"


async def test_un_invitado_no_es_operador(entorno: Entorno) -> None:
    luis = UsuarioResuelto(usuario_id="luis", nombre="Luis", rol=Rol.INVITADO, agentes=("dev",))
    h = await vincular_async(entorno.store, entorno.gate, luis, "dev-l", "tok-luis")
    r = await entorno.http.post("/v1/sessions", json={"agent_id": "dev"}, headers=h)
    sid = r.json()["sesion"]["session_id"]

    r = await entorno.http.post(f"/v1/sessions/{sid}/messages", json={"texto": "hola"}, headers=h)
    assert r.status_code == 202
    await entorno.esperar()

    assert entorno.run_agent.llamadas[0]["es_operador"] is False
    assert entorno.run_agent.llamadas[0]["identidad"] == IdentityScope("user", "luis")


async def test_el_turno_actualiza_la_sesion(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()
    antes = await entorno.app.state.sesiones.obtener("marta", sid)
    await asyncio.sleep(0.01)
    await entorno.enviar(sid)
    await entorno.esperar()

    despues = await entorno.app.state.sesiones.obtener("marta", sid)
    assert isinstance(antes, Sesion) and isinstance(despues, Sesion)
    assert despues.actualizada > antes.actualizada


# --- scope ocupado: encolado ---------------------------------------------------------


async def test_con_el_scope_ocupado_se_persiste_y_se_responde_encolado(
    entorno: Entorno,
) -> None:
    sid = await entorno.crear_sesion()
    assert await entorno.registro.try_mark_busy(("dev", "gateway", sid))
    entorno.eventos.clear()

    r = await entorno.enviar(sid, "agregá también esto")
    await entorno.esperar()

    assert r.status_code == 202
    assert r.json() == {"estado": "encolado"}
    assert entorno.run_agent.llamadas == []
    assert entorno.tipos() == ["message.created", "inflight.ack"]
    assert entorno.payloads("inflight.ack") == [{"session_id": sid}]
    # El mensaje no se perdió: quedó en el historial para que el loop vivo lo drene.
    pagina = await entorno.historial.load_page("dev", "gateway", sid, None, 10)
    assert [(m.role, m.content) for _, m in pagina] == [(Role.USER, "agregá también esto")]
    assert INFLIGHT_ACK  # el ACK compartido existe; el canal manda el evento, no el texto


# --- fallos --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "clase"),
    [
        (RuntimeError("clave-secreta-123"), "exception"),
        (TimeoutError(), "timeout"),
    ],
)
async def test_un_turno_fallido_publica_turn_failed_clasificado_sin_texto_de_la_excepcion(
    entorno: Entorno, error: BaseException, clase: str
) -> None:
    entorno.run_agent.error = error
    sid = await entorno.crear_sesion()
    entorno.eventos.clear()

    r = await entorno.enviar(sid)
    await entorno.esperar()

    assert r.status_code == 202
    assert entorno.tipos() == ["message.created", "turn.started", "turn.failed"]
    assert entorno.payloads("turn.failed") == [{"session_id": sid, "error_clase": clase}]
    assert "clave-secreta-123" not in repr(entorno.eventos)
    # El scope quedó libre: el siguiente mensaje arranca otro turno, no se encola.
    assert await entorno.registro.try_mark_busy(("dev", "gateway", sid))


async def test_max_iteraciones_se_clasifica(entorno: Entorno) -> None:
    from inaki.shared.errors import ToolLoopMaxIterationsError

    entorno.run_agent.error = ToolLoopMaxIterationsError("tope")
    sid = await entorno.crear_sesion()
    await entorno.enviar(sid)
    await entorno.esperar()

    assert entorno.payloads("turn.failed")[0]["error_clase"] == "max_iterations"


# --- trabajando y cancelar -----------------------------------------------------------


async def test_trabajando_es_true_durante_el_turno_y_false_despues(entorno: Entorno) -> None:
    entorno.run_agent.espera = asyncio.Event()
    sid = await entorno.crear_sesion()

    await entorno.enviar(sid)
    await asyncio.wait_for(entorno.run_agent.arranco.wait(), 2)
    durante = await entorno.http.get("/v1/sessions", headers=entorno.headers)
    fila = next(s for s in durante.json()["sesiones"] if s["session_id"] == sid)
    assert fila["trabajando"] is True
    otras = [s for s in durante.json()["sesiones"] if s["session_id"] != sid]
    assert otras and all(s["trabajando"] is False for s in otras)

    entorno.run_agent.espera.set()
    await entorno.esperar()
    despues = await entorno.http.get("/v1/sessions", headers=entorno.headers)
    assert all(s["trabajando"] is False for s in despues.json()["sesiones"])


async def test_un_mensaje_encolado_no_apaga_trabajando_del_turno_vivo(entorno: Entorno) -> None:
    entorno.run_agent.espera = asyncio.Event()
    sid = await entorno.crear_sesion()
    turnos = entorno.app.state.turnos
    await entorno.enviar(sid, "a")
    await asyncio.wait_for(entorno.run_agent.arranco.wait(), 2)

    r = await entorno.enviar(sid, "b")
    assert r.json() == {"estado": "encolado"}
    await asyncio.sleep(0.05)  # la tarea del encolado ya terminó

    assert turnos.trabajando("dev", sid)
    entorno.run_agent.espera.set()
    await entorno.esperar()
    assert not turnos.trabajando("dev", sid)


async def test_trabajando_sigue_para_el_turno_nuevo_mientras_el_viejo_cierra(
    entorno: Entorno,
) -> None:
    turnos = entorno.app.state.turnos
    original = turnos._cerrar_turno
    seguir = asyncio.Event()

    async def lento(*args: Any, **kw: Any) -> None:
        await seguir.wait()
        await original(*args, **kw)

    turnos._cerrar_turno = lento
    sid = await entorno.crear_sesion()
    assert (await entorno.enviar(sid, "a")).json() == {"estado": "iniciado"}
    await asyncio.sleep(0.05)  # el viejo ya soltó el scope y está cerrando

    entorno.run_agent.espera = asyncio.Event()
    entorno.run_agent.arranco.clear()
    assert (await entorno.enviar(sid, "b")).json() == {"estado": "iniciado"}
    await asyncio.wait_for(entorno.run_agent.arranco.wait(), 2)
    seguir.set()
    await asyncio.sleep(0.1)  # el viejo termina su cierre

    assert turnos.trabajando("dev", sid)
    entorno.run_agent.espera.set()
    await entorno.esperar()
    assert not turnos.trabajando("dev", sid)


async def test_cancelar_pide_la_cancelacion_del_scope_de_la_sesion(entorno: Entorno) -> None:
    entorno.run_agent.espera = asyncio.Event()
    sid = await entorno.crear_sesion()
    await entorno.enviar(sid)
    await asyncio.wait_for(entorno.run_agent.arranco.wait(), 2)

    r = await entorno.http.post(f"/v1/sessions/{sid}/cancel", headers=entorno.headers)

    assert r.status_code == 200
    assert r.json() == {"cancelado": True}
    assert entorno.registro.cancelados == [("dev", "gateway", sid)]
    entorno.run_agent.espera.set()
    await entorno.esperar()


async def test_cancelar_sin_turno_en_curso_es_false(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()

    r = await entorno.http.post(f"/v1/sessions/{sid}/cancel", headers=entorno.headers)

    assert r.status_code == 200
    assert r.json() == {"cancelado": False}


# --- validación y aislamiento --------------------------------------------------------


@pytest.mark.parametrize(
    "cuerpo",
    [{"texto": ""}, {"texto": "   \n"}, {"texto": "x" * 20001}, {}, {"texto": 5}],
)
async def test_el_cuerpo_invalido_es_422(entorno: Entorno, cuerpo: dict[str, Any]) -> None:
    sid = await entorno.crear_sesion()

    r = await entorno.http.post(
        f"/v1/sessions/{sid}/messages", json=cuerpo, headers=entorno.headers
    )

    assert r.status_code == 422
    assert r.json()["error"] == "solicitud_invalida"
    assert entorno.run_agent.llamadas == []


async def test_una_sesion_ajena_o_inexistente_es_404(entorno: Entorno) -> None:
    luis = UsuarioResuelto(usuario_id="luis", nombre="Luis", rol=Rol.INVITADO, agentes=("dev",))
    h_luis = await vincular_async(entorno.store, entorno.gate, luis, "dev-l", "tok-luis")
    sid = await entorno.crear_sesion()

    for destino in (sid, "no-existe"):
        r = await entorno.http.post(
            f"/v1/sessions/{destino}/messages", json={"texto": "hola"}, headers=h_luis
        )
        assert r.status_code == 404
        assert r.json()["error"] == "sesion_no_encontrada"
        r = await entorno.http.post(f"/v1/sessions/{destino}/cancel", headers=h_luis)
        assert r.status_code == 404
    assert entorno.run_agent.llamadas == []


async def test_un_agente_que_el_usuario_ya_no_tiene_permitido_es_404(entorno: Entorno) -> None:
    luis = UsuarioResuelto(usuario_id="luis", nombre="Luis", rol=Rol.INVITADO, agentes=("dev",))
    h_luis = await vincular_async(entorno.store, entorno.gate, luis, "dev-l", "tok-luis")
    # Una sesión de Luis sobre "ana" (se la quitaron después de crearla).
    sesion = await entorno.app.state.sesiones.crear(
        "luis", "ana", "persistente", None, __import__("datetime").datetime.now()
    )

    r = await entorno.http.post(
        f"/v1/sessions/{sesion.session_id}/messages", json={"texto": "hola"}, headers=h_luis
    )

    assert r.status_code == 404
    assert r.json()["error"] == "agente_no_disponible"
    assert entorno.run_agent.llamadas == []


async def test_las_rutas_del_turno_exigen_bearer(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()
    assert (
        await entorno.http.post(f"/v1/sessions/{sid}/messages", json={"texto": "x"})
    ).status_code == 401
    assert (await entorno.http.post(f"/v1/sessions/{sid}/cancel")).status_code == 401


# --- drenaje en stop() ---------------------------------------------------------------


async def test_drenar_espera_a_que_termine_el_turno_en_vuelo(entorno: Entorno) -> None:
    entorno.run_agent.espera = asyncio.Event()
    sid = await entorno.crear_sesion()
    await entorno.enviar(sid)
    await asyncio.wait_for(entorno.run_agent.arranco.wait(), 2)

    asyncio.get_running_loop().call_later(0.05, entorno.run_agent.espera.set)
    await entorno.app.state.turnos.drenar(2.0)

    assert entorno.tipos()[-2:] == ["message.created", "turn.finished"]
    assert entorno.app.state.turnos.trabajando("dev", sid) is False


async def test_drenar_cancela_el_turno_que_no_termina_a_tiempo(entorno: Entorno) -> None:
    entorno.run_agent.espera = asyncio.Event()  # nunca se libera
    sid = await entorno.crear_sesion()
    await entorno.enviar(sid)
    await asyncio.wait_for(entorno.run_agent.arranco.wait(), 2)

    await entorno.app.state.turnos.drenar(0.05)

    assert entorno.payloads("turn.failed") == [{"session_id": sid, "error_clase": "cancelado"}]
    assert entorno.app.state.turnos.trabajando("dev", sid) is False
    assert await entorno.registro.try_mark_busy(("dev", "gateway", sid))  # scope liberado


async def test_cerrado_el_gestor_no_acepta_turnos_nuevos(entorno: Entorno) -> None:
    sid = await entorno.crear_sesion()
    await entorno.app.state.turnos.drenar(0.1)

    r = await entorno.enviar(sid)

    assert r.status_code == 503
    assert r.json()["error"] == "servidor_reiniciando"
    assert entorno.run_agent.llamadas == []
