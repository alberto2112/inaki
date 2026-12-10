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

from inaki.channels.gateway.adjuntos_efimeros import AlmacenEfimero
from inaki.channels.gateway.app import create_app
from inaki.channels.gateway.efimeros import TracerSinContenido
from inaki.channels.gateway.errores import ErrorApi
from inaki.channels.gateway.store import SqliteDispositivos
from inaki.kernel.domain.conversation_state import ConversationState
from inaki.kernel.domain.identity import Rol, UsuarioResuelto
from inaki.kernel.ports.turn_tracer_port import ITurnTracer
from inaki.kernel.run_agent import TurnoInyectado
from inaki.memory.adapters.sqlite_history_store import SQLiteHistoryStore
from inaki.shared.errors import TranscriptionError
from inaki.shared.message import Message, Role
from tests.channels.gateway.conftest import agente_falso, vincular_async
from tests.channels.gateway.test_media import TranscriptorFalso
from tests.conftest import FakeIdentityGate

MARTA = UsuarioResuelto(usuario_id="marta", nombre="Marta", rol=Rol.OPERADOR, agentes=None)
LUIS = UsuarioResuelto(usuario_id="luis", nombre="Luis", rol=Rol.INVITADO, agentes=("dev",))
EPH = "eph-0123456789"
JPEG = b"\xff\xd8\xff\xe0fake-jpeg-bytes"


class AgenteEfimeroFalso:
    """``run_agent`` con ``execute_inyectado`` guionado: ``pasos`` corre dentro del turno,
    ``espera`` lo retiene y ``drenar`` hace lo que el kernel (vaciar la cola in-flight)."""

    def __init__(self, respuesta: str = "hola humano") -> None:
        self.respuesta = respuesta
        self.pasos: Callable[[Any], Awaitable[None]] | None = None
        self.error: BaseException | None = None
        self.espera: asyncio.Event | None = None
        self.arranco = asyncio.Event()
        self.llamadas: list[dict[str, Any]] = []
        # Corre tras vaciar la cola del turno ``i`` (0 = el original): lo que se encola acá
        # llega "tarde", cuando el kernel ya pasó su último checkpoint.
        self.tras_drenar: Callable[[int], Awaitable[None]] | None = None

    async def execute_inyectado(self, **kw: Any) -> TurnoInyectado:
        self.llamadas.append(kw)
        self.arranco.set()
        if self.pasos is not None:
            await self.pasos(kw["intermediate_sink"])
        if self.espera is not None:
            await self.espera.wait()
        if self.error is not None:
            raise self.error
        drenados = await kw["inflight"].pendientes()
        if self.tras_drenar is not None:
            await self.tras_drenar(len(self.llamadas) - 1)
        nuevos = [
            Message(role=Role.USER, content=kw["user_input"]),
            *drenados,
            Message(role=Role.ASSISTANT, content=self.respuesta),
        ]
        return TurnoInyectado(
            respuesta=self.respuesta,
            mensajes_nuevos=nuevos,
            estado=ConversationState(sticky_tools={"web_search": 2}),
        )


class Entorno:
    def __init__(
        self,
        app: Any,
        http: httpx.AsyncClient,
        run_agent: AgenteEfimeroFalso,
        historial: SQLiteHistoryStore,
        headers: dict[str, str],
        headers_luis: dict[str, str],
        workspace: Path,
        transcriptor: TranscriptorFalso,
    ) -> None:
        self.app = app
        self.http = http
        self.run_agent = run_agent
        self.historial = historial
        self.headers = headers
        self.headers_luis = headers_luis
        self.workspace = workspace
        self.transcriptor = transcriptor

    @property
    def raiz(self) -> Path:
        return self.workspace / "gateway" / "efimeras"

    @staticmethod
    def datos(**extra: Any) -> dict[str, Any]:
        base: dict[str, Any] = {
            "agent_id": "dev",
            "eph_id": EPH,
            "historial": [],
            "estado": None,
            "texto": "hola",
        }
        base.update(extra)
        return base

    async def turno(self, headers: dict[str, str] | None = None, **extra: Any) -> httpx.Response:
        return await self.http.post(
            "/v1/ephemeral/turn",
            json=self.datos(**extra),
            headers=headers or self.headers,
        )

    async def turno_multipart(
        self,
        ficheros: list[tuple[str, tuple[str, bytes, str]]],
        headers: dict[str, str] | None = None,
        **extra: Any,
    ) -> httpx.Response:
        partes: list[Any] = [("datos", (None, json.dumps(self.datos(**extra))))]
        partes.extend(ficheros)
        return await self.http.post(
            "/v1/ephemeral/turn", files=partes, headers=headers or self.headers
        )


def sse(texto: str) -> list[tuple[str, dict[str, Any]]]:
    """Los eventos de un cuerpo SSE (los comentarios ``: ping`` no cuentan)."""
    salida = []
    for bloque in texto.split("\n\n"):
        evento, datos = None, None
        for linea in bloque.splitlines():
            if linea.startswith("event: "):
                evento = linea[7:]
            elif linea.startswith("data: "):
                datos = json.loads(linea[6:])
        if evento is not None:
            salida.append((evento, datos or {}))
    return salida


def tipos(texto: str) -> list[str]:
    return [t for t, _ in sse(texto)]


@pytest.fixture
async def entorno(
    tmp_path: Path, fake_identity_gate: FakeIdentityGate, historial: SQLiteHistoryStore
) -> AsyncIterator[Entorno]:
    run_agent = AgenteEfimeroFalso()
    transcriptor = TranscriptorFalso()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    store = SqliteDispositivos(tmp_path / "gateway.db")
    agentes = {
        aid: agente_falso(
            aid,
            historial,
            run_agent=run_agent,
            workspace=workspace,
            transcribe_audio=transcriptor,
        )
        for aid in ("dev", "ana")
    }
    app = create_app(
        store=store,
        identity_gate=fake_identity_gate,
        agentes=agentes,  # type: ignore[arg-type]
        rate_limit_per_minute=10000,
        sse_heartbeat_seconds=0.05,
    )
    headers = await vincular_async(store, fake_identity_gate, MARTA, "dev-m", "tok-marta")
    headers_luis = await vincular_async(store, fake_identity_gate, LUIS, "dev-l", "tok-luis")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gateway"
    ) as http:
        yield Entorno(
            app, http, run_agent, historial, headers, headers_luis, workspace, transcriptor
        )
        await app.state.efimeros.drenar(0.5)


# --- el stream ------------------------------------------------------------------------


async def test_el_stream_cierra_con_final_con_mensajes_nuevos_y_estado(entorno: Entorno) -> None:
    async def pasos(sink: Any) -> None:
        await sink.thinking()
        await sink.tool_started("web_search")
        await sink.tool_finished("web_search", True)
        await sink.emit("voy a buscar")

    entorno.run_agent.pasos = pasos

    r = await entorno.turno(texto="qué hora es")

    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert tipos(r.text) == [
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


async def test_el_historial_llega_tal_como_se_mando(entorno: Entorno) -> None:
    historial: list[dict[str, Any]] = [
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
    r = await entorno.turno(historial=historial, estado={"sticky_tools": {"a": 1}})
    assert r.status_code == 200

    kw = entorno.run_agent.llamadas[0]
    recibido = kw["historial"]
    assert [m.role for m in recibido] == [Role.USER, Role.ASSISTANT, Role.TOOL, Role.ASSISTANT]
    assert recibido[1].tool_calls == historial[1]["tool_calls"]
    assert recibido[2].tool_call_id == "c1"
    assert kw["estado"] == ConversationState(sticky_tools={"a": 1})


async def test_el_turno_recibe_identidad_operador_y_scope_efimero(entorno: Entorno) -> None:
    await entorno.turno()
    kw = entorno.run_agent.llamadas[0]
    assert kw["channel"] == "gateway"
    assert kw["chat_id"] == f"eph:{EPH}"
    assert kw["identidad"] == ("user", "marta")
    assert kw["es_operador"] is True
    assert kw["user_input"] == "hola"
    ctx = kw["ctx"]
    assert (ctx.channel_type, ctx.user_id, ctx.chat_id) == ("gateway", "marta", f"eph:{EPH}")
    assert ctx.reply_to is None

    await entorno.turno(headers=entorno.headers_luis, eph_id="eph-luis-0001")
    assert entorno.run_agent.llamadas[1]["es_operador"] is False


async def test_no_deja_rastro_en_history_ni_en_eventos(entorno: Entorno) -> None:
    await entorno.turno()
    assert await entorno.historial.load_page("dev", "gateway", f"eph:{EPH}", None, 10) == []
    assert await entorno.app.state.sesiones.eventos_desde("marta", 0) == []
    assert entorno.app.state.hub.suscriptores("marta") == 0


async def test_un_fallo_del_turno_sale_clasificado_sin_el_texto_de_la_excepcion(
    entorno: Entorno,
) -> None:
    entorno.run_agent.error = RuntimeError("clave-secreta-sk-123")
    r = await entorno.turno()
    assert r.status_code == 200
    assert sse(r.text)[-1] == ("turn.failed", {"error_clase": "exception"})
    assert "clave-secreta" not in r.text

    entorno.run_agent.error = TimeoutError()
    r = await entorno.turno()
    assert sse(r.text)[-1] == ("turn.failed", {"error_clase": "timeout"})


async def test_latido_mientras_el_turno_corre(entorno: Entorno) -> None:
    async def lento(_: Any) -> None:
        await asyncio.sleep(0.25)

    entorno.run_agent.pasos = lento
    r = await entorno.turno()
    assert r.text.count(": ping") >= 2
    assert tipos(r.text)[-1] == "final"


# --- validación -----------------------------------------------------------------------


@pytest.mark.parametrize("eph_id", ["corto", "con espacios 123", "x" * 65, "../../etc/passw"])
async def test_eph_id_invalido_es_422(entorno: Entorno, eph_id: str) -> None:
    r = await entorno.turno(eph_id=eph_id)
    assert r.status_code == 422
    assert r.json()["error"] == "solicitud_invalida"
    assert entorno.run_agent.llamadas == []


async def test_rol_invalido_es_422(entorno: Entorno) -> None:
    for rol in ("hacker", "system"):
        r = await entorno.turno(historial=[{"role": rol, "content": "x"}])
        assert r.status_code == 422, rol
    assert entorno.run_agent.llamadas == []


async def test_thinking_y_provider_content_se_rechazan(entorno: Entorno) -> None:
    for campo, valor in (("thinking", "pienso"), ("provider_content", {"a": 1})):
        r = await entorno.turno(historial=[{"role": "assistant", "content": "x", campo: valor}])
        assert r.status_code == 422, campo
        assert campo in r.json()["detalle"]


async def test_demasiados_mensajes_es_422_con_el_motivo(entorno: Entorno) -> None:
    from inaki.channels.gateway.efimeros import HISTORIAL_MAX_MENSAJES

    historial = [{"role": "user", "content": "x"}] * (HISTORIAL_MAX_MENSAJES + 1)
    r = await entorno.turno(historial=historial)
    assert r.status_code == 422
    assert r.json()["error"] == "historial_demasiado_grande"
    assert str(HISTORIAL_MAX_MENSAJES) in r.json()["detalle"]


async def test_historial_demasiado_pesado_es_422_con_el_motivo(entorno: Entorno) -> None:
    from inaki.channels.gateway.efimeros import HISTORIAL_MAX_BYTES

    historial = [{"role": "user", "content": "x" * (HISTORIAL_MAX_BYTES // 2 + 10)}] * 2
    r = await entorno.turno(historial=historial)
    assert r.status_code == 422
    assert r.json()["error"] == "historial_demasiado_grande"
    assert entorno.run_agent.llamadas == []


async def test_estado_invalido_es_422(entorno: Entorno) -> None:
    r = await entorno.turno(estado={"sticky_tools": {"a": "no-es-un-entero"}})
    assert r.status_code == 422


async def test_agente_ajeno_o_inexistente_es_404(entorno: Entorno) -> None:
    r = await entorno.turno(headers=entorno.headers_luis, agent_id="ana")  # LUIS solo tiene dev
    assert r.status_code == 404
    assert r.json()["error"] == "agente_no_disponible"
    r = await entorno.turno(agent_id="zzz")
    assert r.status_code == 404
    assert entorno.run_agent.llamadas == []


async def test_sin_bearer_es_401(entorno: Entorno) -> None:
    r = await entorno.http.post("/v1/ephemeral/turn", json=entorno.datos())
    assert r.status_code == 401


async def test_sin_texto_ni_media_es_422(entorno: Entorno) -> None:
    r = await entorno.turno(texto="  ")
    assert r.status_code == 422


# --- in-flight ------------------------------------------------------------------------


async def test_un_segundo_post_durante_el_turno_va_a_la_cola_y_responde_ack(
    entorno: Entorno,
) -> None:
    entorno.run_agent.espera = asyncio.Event()
    primero = asyncio.create_task(entorno.turno(texto="primero"))
    await asyncio.wait_for(entorno.run_agent.arranco.wait(), 2)

    segundo = await entorno.turno(texto="ah, y también esto")
    assert segundo.status_code == 200
    assert tipos(segundo.text) == ["inflight.ack"]
    assert len(entorno.run_agent.llamadas) == 1  # no arrancó otro turno

    entorno.run_agent.espera.set()
    r = await primero
    final = sse(r.text)[-1][1]
    assert [(m["role"], m["content"]) for m in final["mensajes_nuevos"]] == [
        ("user", "primero"),
        ("user", "ah, y también esto"),
        ("assistant", "hola humano"),
    ]
    assert await entorno.historial.load_page("dev", "gateway", f"eph:{EPH}", None, 10) == []


async def test_el_mismo_eph_id_de_otro_usuario_no_se_cuela_en_el_turno(entorno: Entorno) -> None:
    entorno.run_agent.espera = asyncio.Event()
    primero = asyncio.create_task(entorno.turno(texto="de marta"))
    await asyncio.wait_for(entorno.run_agent.arranco.wait(), 2)

    ajeno = asyncio.create_task(entorno.turno(headers=entorno.headers_luis, texto="de luis"))
    await asyncio.sleep(0.05)
    assert len(entorno.run_agent.llamadas) == 2  # turno propio de luis, no ack en el de marta

    entorno.run_agent.espera.set()
    r1, r2 = await asyncio.gather(primero, ajeno)
    contenidos = [m["content"] for m in sse(r1.text)[-1][1]["mensajes_nuevos"]]
    assert "de luis" not in contenidos
    assert tipos(r2.text)[-1] == "final"


async def test_tras_terminar_un_turno_el_eph_id_vuelve_a_aceptar_turnos(entorno: Entorno) -> None:
    await entorno.turno()
    r = await entorno.turno(texto="otra")
    assert tipos(r.text)[-1] == "final"
    assert len(entorno.run_agent.llamadas) == 2


async def test_stop_cancela_el_turno_efimero_y_lo_cuenta(entorno: Entorno) -> None:
    entorno.run_agent.espera = asyncio.Event()
    primero = asyncio.create_task(entorno.turno())
    await asyncio.wait_for(entorno.run_agent.arranco.wait(), 2)

    await entorno.app.state.efimeros.drenar(0.05)
    r = await asyncio.wait_for(primero, 2)
    assert sse(r.text)[-1] == ("turn.failed", {"error_clase": "cancelado"})

    r = await entorno.turno()  # ya no se aceptan turnos
    assert r.status_code == 503
    entorno.app.state.efimeros.reabrir()


# --- tracer ---------------------------------------------------------------------------


class _Grabador(ITurnTracer):
    def __init__(self) -> None:
        self.contexto: dict[str, object] = {}
        self.eventos: list[tuple[str, dict[str, object]]] = []

    def bind(self, **context: object) -> ITurnTracer:
        hijo = _Grabador()
        hijo.contexto = {**self.contexto, **context}
        hijo.eventos = self.eventos
        return hijo

    def trace(self, event: str, **fields: object) -> None:
        self.eventos.append((event, fields))


def test_el_tracer_descarta_todo_lo_que_puede_llevar_texto_del_usuario() -> None:
    base = _Grabador()
    tracer = TracerSinContenido(base).bind(agent_id="dev", turn_id="t1", extra="secreto")
    tracer.trace("turn.start", user_input="mi clave", ephemeral=False, es_operador=True)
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

    assert [e for e, _ in base.eventos] == [
        "turn.start",
        "prompt.assembled",
        "llm.response",
        "tool.call",
        "tool.result",
        "turn.end",
    ]
    prohibidas = {"user_input", "system_prompt", "messages", "text", "args", "output", "response"}
    for _, campos in base.eventos:
        assert not prohibidas & set(campos)
    assert base.eventos[0][1] == {"ephemeral": False, "es_operador": True}
    assert base.eventos[3][1] == {"tool": "web", "call_id": "c1"}
    assert base.eventos[4][1]["success"] is True
    assert base.eventos[1][1] == {"knowledge_chunks": 2}


def test_el_tracer_no_deja_pasar_contenido_con_otro_nombre() -> None:
    base = _Grabador()
    tracer = TracerSinContenido(base)
    tracer.trace("evento.nuevo", cosa_inventada="texto del usuario", tool="x")
    assert base.eventos == [("evento.nuevo", {"tool": "x"})]
    hijo = tracer.bind(chat_id="eph:abc", texto_libre="no")
    hijo.trace("x")
    assert isinstance(hijo, TracerSinContenido)


async def test_el_turno_corre_con_un_tracer_sin_contenido(entorno: Entorno) -> None:
    await entorno.turno()
    assert isinstance(entorno.run_agent.llamadas[0]["tracer"], TracerSinContenido)


# --- adjuntos temporales --------------------------------------------------------------


async def test_un_fichero_se_guarda_en_la_carpeta_efimera_y_va_como_bloque(
    entorno: Entorno,
) -> None:
    r = await entorno.turno_multipart(
        [("files[]", ("../../informe final.pdf", b"%PDF-1", "application/pdf"))], texto="mirá"
    )
    assert r.status_code == 200
    destino = entorno.raiz / EPH
    guardados = [p for p in destino.iterdir() if not p.name.startswith(".")]
    assert len(guardados) == 1
    assert guardados[0].read_bytes() == b"%PDF-1"
    assert guardados[0].name.endswith("informe final.pdf") and "/" not in guardados[0].name
    texto = entorno.run_agent.llamadas[0]["user_input"]
    assert str(guardados[0]) in texto and "mirá" in texto and texto.startswith("@file")
    # no entra en el almacén persistente (sha256 compartido): solo bajo efimeras/
    assert not [p for p in (entorno.workspace / "gateway").iterdir() if p.is_file()]


async def test_la_voz_se_transcribe_dentro_del_bloque(entorno: Entorno) -> None:
    entorno.transcriptor.texto = "qué hora es"
    r = await entorno.http.post(
        "/v1/ephemeral/turn",
        files=[
            ("datos", (None, json.dumps(entorno.datos(texto="")))),
            ("voz", ("nota.ogg", b"OggS-fake", "audio/ogg")),
        ],
        headers=entorno.headers,
    )
    assert r.status_code == 200
    texto = entorno.run_agent.llamadas[0]["user_input"]
    assert texto.startswith("@audio") and "qué hora es" in texto
    assert entorno.transcriptor.llamadas == [(b"OggS-fake", "audio/ogg")]


async def test_una_voz_que_no_se_puede_transcribir_es_422_sin_turno(entorno: Entorno) -> None:
    entorno.transcriptor.error = TranscriptionError("boom-secreto")
    r = await entorno.http.post(
        "/v1/ephemeral/turn",
        files=[
            ("datos", (None, json.dumps(entorno.datos(texto="")))),
            ("voz", ("nota.ogg", b"OggS-fake", "audio/ogg")),
        ],
        headers=entorno.headers,
    )
    assert r.status_code == 422
    assert r.json()["error"] == "transcripcion_fallida"
    assert "boom-secreto" not in r.text
    assert entorno.run_agent.llamadas == []


async def test_una_foto_va_como_bloque_plano_sin_process_photo(entorno: Entorno) -> None:
    r = await entorno.turno_multipart(
        [("files[]", ("foto.jpg", JPEG, "image/jpeg"))], texto="quién es"
    )
    assert r.status_code == 200
    texto = entorno.run_agent.llamadas[0]["user_input"]
    assert texto.startswith("@photo") and "quién es" in texto


async def test_varios_ficheros_van_como_album(entorno: Entorno) -> None:
    r = await entorno.turno_multipart(
        [
            ("files[]", ("a.txt", b"uno", "text/plain")),
            ("files[]", ("b.txt", b"dos", "text/plain")),
        ]
    )
    assert r.status_code == 200
    assert entorno.run_agent.llamadas[0]["user_input"].startswith("@album (2 items)")


async def test_delete_del_dueno_borra_la_carpeta_entera(entorno: Entorno) -> None:
    await entorno.turno_multipart([("files[]", ("a.txt", b"uno", "text/plain"))])
    assert (entorno.raiz / EPH).is_dir()

    r = await entorno.http.delete(f"/v1/ephemeral/{EPH}", headers=entorno.headers)
    assert r.status_code == 204
    assert not (entorno.raiz / EPH).exists()


async def test_delete_ajeno_o_desconocido_es_404_y_no_borra(entorno: Entorno) -> None:
    await entorno.turno_multipart([("files[]", ("a.txt", b"uno", "text/plain"))])

    r = await entorno.http.delete(f"/v1/ephemeral/{EPH}", headers=entorno.headers_luis)
    assert r.status_code == 404
    assert (entorno.raiz / EPH).is_dir()

    r = await entorno.http.delete("/v1/ephemeral/no-existe-123", headers=entorno.headers)
    assert r.status_code == 404
    r = await entorno.http.delete("/v1/ephemeral/..", headers=entorno.headers)
    assert r.status_code == 404
    r = await entorno.http.delete(f"/v1/ephemeral/{EPH}")
    assert r.status_code == 401


async def test_subir_a_la_carpeta_de_otro_usuario_es_409(entorno: Entorno) -> None:
    await entorno.turno_multipart([("files[]", ("a.txt", b"uno", "text/plain"))])
    r = await entorno.turno_multipart(
        [("files[]", ("b.txt", b"dos", "text/plain"))], headers=entorno.headers_luis
    )
    assert r.status_code == 409
    assert len(list((entorno.raiz / EPH).iterdir())) == 2  # .dueno + a.txt


# --- barrido --------------------------------------------------------------------------


def _viejo(ruta: Path, horas: float) -> None:
    t = time.time() - horas * 3600
    for p in [ruta, *ruta.iterdir()]:
        os.utime(p, (t, t))


async def test_el_barrido_borra_lo_vencido_y_deja_lo_fresco(tmp_path: Path) -> None:
    almacen = AlmacenEfimero()
    ws = tmp_path / "ws"
    for nombre, horas in (("viejo-12345678", 30.0), ("fresco-1234567", 1.0)):
        await almacen.guardar(
            workspace=str(ws),
            usuario_id="marta",
            eph_id=nombre,
            nombre="a.txt",
            mime="text/plain",
            datos=b"x",
        )
        _viejo(ws / "gateway" / "efimeras" / nombre, horas)

    borrados = await almacen.barrer([str(ws)], ttl_horas=24)

    assert borrados == 1
    assert not (ws / "gateway" / "efimeras" / "viejo-12345678").exists()
    assert (ws / "gateway" / "efimeras" / "fresco-1234567").is_dir()


async def test_el_barrido_no_toca_symlinks_ni_nombres_invalidos(tmp_path: Path) -> None:
    almacen = AlmacenEfimero()
    ws = tmp_path / "ws"
    raiz = ws / "gateway" / "efimeras"
    raiz.mkdir(parents=True)
    afuera = tmp_path / "afuera"
    afuera.mkdir()
    (afuera / "valioso.txt").write_text("no me borres")
    (raiz / "enlace-12345678").symlink_to(afuera, target_is_directory=True)
    malo = raiz / "nombre malo"
    malo.mkdir()
    (malo / "x").write_text("x")
    fichero_suelto = raiz / "suelto-12345678"
    fichero_suelto.write_text("no es un directorio")
    for p in (afuera, malo, fichero_suelto):
        os.utime(p, (0, 0))

    borrados = await almacen.barrer([str(ws)], ttl_horas=24)

    assert borrados == 0
    assert (afuera / "valioso.txt").read_text() == "no me borres"
    assert (raiz / "enlace-12345678").is_symlink()
    assert malo.is_dir() and fichero_suelto.is_file()


async def test_el_barrido_sin_carpeta_no_falla(tmp_path: Path) -> None:
    assert await AlmacenEfimero().barrer([str(tmp_path / "no-existe")], ttl_horas=24) == 0
    assert await AlmacenEfimero().barrer([""], ttl_horas=24) == 0


async def test_borrar_rechaza_un_symlink(tmp_path: Path) -> None:
    almacen = AlmacenEfimero()
    ws = tmp_path / "ws"
    raiz = ws / "gateway" / "efimeras"
    raiz.mkdir(parents=True)
    afuera = tmp_path / "afuera"
    afuera.mkdir()
    (afuera / ".dueno").write_text("marta")
    (raiz / "enlace-12345678").symlink_to(afuera, target_is_directory=True)

    assert await almacen.borrar([str(ws)], "enlace-12345678", "marta") is False
    assert afuera.is_dir()


# --- in-flight: incorporar y encadenar (L11) ---------------------------------------------


async def test_lo_que_llega_tarde_corre_un_turno_encadenado_en_el_mismo_stream(
    entorno: Entorno,
) -> None:
    async def tarde(i: int) -> None:
        if i == 0:
            for texto in ("tarde uno", "tarde dos"):
                ack = await entorno.turno(texto=texto)
                assert tipos(ack.text) == ["inflight.ack"]

    entorno.run_agent.tras_drenar = tarde
    previo = [{"role": "user", "content": "uno"}]

    r = await entorno.turno(texto="primero", historial=previo, estado={"sticky_tools": {"a": 1}})

    eventos = sse(r.text)
    assert tipos(r.text) == ["turn.started", "turn.started", "final"]
    assert len(entorno.run_agent.llamadas) == 2
    segundo = entorno.run_agent.llamadas[1]
    assert segundo["user_input"] == "tarde uno\ntarde dos"
    assert [(m.role, m.content) for m in segundo["historial"]] == [
        (Role.USER, "uno"),
        (Role.USER, "primero"),
        (Role.ASSISTANT, "hola humano"),
    ]
    assert segundo["estado"] == ConversationState(sticky_tools={"web_search": 2})
    assert segundo["inflight"] is entorno.run_agent.llamadas[0]["inflight"]
    final = eventos[-1][1]
    assert "no_incorporados" not in final
    assert [(m["role"], m["content"]) for m in final["mensajes_nuevos"]] == [
        ("user", "primero"),
        ("assistant", "hola humano"),
        ("user", "tarde uno\ntarde dos"),
        ("assistant", "hola humano"),
    ]
    assert final["estado"] == {"sticky_skills": {}, "sticky_tools": {"web_search": 2}}
    assert not entorno.app.state.efimeros.corriendo("marta", "dev", EPH)


async def test_los_mensajes_que_llegan_durante_el_turno_encadenado_los_drena_ese_turno(
    entorno: Entorno,
) -> None:
    async def tarde(i: int) -> None:
        if i == 0:
            await entorno.turno(texto="tarde")

    entorno.run_agent.tras_drenar = tarde
    entorno.run_agent.pasos = None

    llegado = False

    async def pasos(_: Any) -> None:
        nonlocal llegado
        if len(entorno.run_agent.llamadas) == 2 and not llegado:
            llegado = True
            await entorno.turno(texto="en el encadenado")

    entorno.run_agent.pasos = pasos
    r = await entorno.turno(texto="primero")

    assert len(entorno.run_agent.llamadas) == 2
    contenidos = [m["content"] for m in sse(r.text)[-1][1]["mensajes_nuevos"]]
    assert "en el encadenado" in contenidos  # lo incorporó el turno encadenado


async def test_el_encadenado_tiene_tope_de_tres_y_el_resto_vuelve_en_final(
    entorno: Entorno,
) -> None:
    async def tarde(i: int) -> None:
        await entorno.turno(texto=f"tarde {i}")

    entorno.run_agent.tras_drenar = tarde
    r = await entorno.turno(texto="primero")

    assert len(entorno.run_agent.llamadas) == 4  # el original + 3 encadenados
    assert [e for e in tipos(r.text) if e == "turn.started"] == ["turn.started"] * 4
    final = sse(r.text)[-1]
    assert final[0] == "final"
    assert final[1]["no_incorporados"] == "tarde 3"
    assert entorno.run_agent.llamadas[3]["user_input"] == "tarde 2"
    assert not entorno.app.state.efimeros.corriendo("marta", "dev", EPH)


async def test_un_fallo_tras_un_ack_devuelve_el_texto_en_turn_failed(entorno: Entorno) -> None:
    entorno.run_agent.espera = asyncio.Event()
    entorno.run_agent.error = RuntimeError("boom")
    primero = asyncio.create_task(entorno.turno(texto="primero"))
    await asyncio.wait_for(entorno.run_agent.arranco.wait(), 2)
    for texto in ("uno", "dos"):
        assert tipos((await entorno.turno(texto=texto)).text) == ["inflight.ack"]

    entorno.run_agent.espera.set()
    r = await primero

    assert sse(r.text)[-1] == (
        "turn.failed",
        {"error_clase": "exception", "no_incorporados": "uno\ndos"},
    )
    assert not entorno.app.state.efimeros.corriendo("marta", "dev", EPH)


async def test_un_fallo_sin_cola_no_agrega_no_incorporados(entorno: Entorno) -> None:
    entorno.run_agent.error = RuntimeError("boom")
    r = await entorno.turno()
    assert sse(r.text)[-1] == ("turn.failed", {"error_clase": "exception"})


async def test_una_cancelacion_por_drenar_devuelve_los_mensajes_con_ack(
    entorno: Entorno,
) -> None:
    entorno.run_agent.espera = asyncio.Event()
    primero = asyncio.create_task(entorno.turno(texto="primero"))
    await asyncio.wait_for(entorno.run_agent.arranco.wait(), 2)
    assert tipos((await entorno.turno(texto="no me pierdas")).text) == ["inflight.ack"]

    await entorno.app.state.efimeros.drenar(0.05)
    r = await asyncio.wait_for(primero, 2)

    assert sse(r.text)[-1] == (
        "turn.failed",
        {"error_clase": "cancelado", "no_incorporados": "no me pierdas"},
    )
    entorno.app.state.efimeros.reabrir()


async def test_un_fallo_en_el_turno_encadenado_tambien_devuelve_lo_encolado(
    entorno: Entorno,
) -> None:
    async def tarde(i: int) -> None:
        if i == 0:
            await entorno.turno(texto="tarde")
        if i == 1:
            await entorno.turno(texto="durante el segundo")
            raise RuntimeError("boom")

    entorno.run_agent.tras_drenar = tarde
    r = await entorno.turno(texto="primero")
    assert sse(r.text)[-1] == (
        "turn.failed",
        {"error_clase": "exception", "no_incorporados": "durante el segundo"},
    )


# --- validación: ids de tool_calls ----------------------------------------------------


@pytest.mark.parametrize("id_malo", [["x"], {"a": 1}, 7, None])
async def test_el_id_de_un_tool_call_debe_ser_una_cadena(entorno: Entorno, id_malo: Any) -> None:
    historial = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": id_malo, "type": "function", "function": {"name": "x"}}],
        }
    ]
    r = await entorno.turno(historial=historial)
    assert r.status_code == 422
    assert r.json()["error"] == "solicitud_invalida"
    assert "tool_calls" in r.json()["detalle"]
    assert entorno.run_agent.llamadas == []


@pytest.mark.parametrize("id_malo", [["x"], {"a": 1}, 7])
async def test_el_tool_call_id_debe_ser_una_cadena(entorno: Entorno, id_malo: Any) -> None:
    r = await entorno.turno(historial=[{"role": "tool", "content": "r", "tool_call_id": id_malo}])
    assert r.status_code == 422
    assert r.json()["error"] == "solicitud_invalida"


# --- borrado y adjuntos: robustez -----------------------------------------------------


async def test_un_fallo_del_rmtree_es_un_500_controlado_sin_traza(
    entorno: Entorno, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import shutil

    await entorno.turno_multipart([("files[]", ("a.txt", b"uno", "text/plain"))])

    def roto(*_: Any, **__: Any) -> None:
        raise OSError(13, "permiso denegado en /ruta/secreta")

    monkeypatch.setattr(shutil, "rmtree", roto)
    caplog.set_level(logging.DEBUG)
    r = await entorno.http.delete(f"/v1/ephemeral/{EPH}", headers=entorno.headers)

    assert r.status_code == 500
    assert set(r.json()) == {"error", "detalle"}
    assert "secreta" not in r.text and "Traceback" not in r.text
    registros = [x for x in caplog.records if "efímera" in x.getMessage()]
    assert registros and all(x.exc_info is None for x in registros)
    assert any("PermissionError" in x.getMessage() for x in registros)


def _sin_ficheros(carpeta: Path) -> bool:
    return not carpeta.exists() or not [p for p in carpeta.iterdir() if not p.name.startswith(".")]


async def _voz(entorno: Entorno, datos: bytes = b"OggS-fake") -> httpx.Response:
    return await entorno.http.post(
        "/v1/ephemeral/turn",
        files=[
            ("datos", (None, json.dumps(entorno.datos(texto="")))),
            ("voz", ("nota.ogg", datos, "audio/ogg")),
        ],
        headers=entorno.headers,
    )


async def test_una_voz_no_transcribible_no_deja_ficheros(entorno: Entorno) -> None:
    entorno.transcriptor.error = TranscriptionError("boom")
    assert (await _voz(entorno)).status_code == 422
    assert not (entorno.raiz / EPH).exists()


async def test_una_voz_demasiado_grande_no_deja_ficheros(entorno: Entorno) -> None:
    entorno.transcriptor.limite = 4
    r = await _voz(entorno)
    assert r.status_code == 422 and r.json()["error"] == "audio_demasiado_grande"
    assert not (entorno.raiz / EPH).exists()


async def test_una_voz_con_la_transcripcion_deshabilitada_no_deja_ficheros(
    entorno: Entorno,
) -> None:
    for agente in entorno.app.state.efimeros._agentes.values():
        agente.transcribe_audio = None
    r = await _voz(entorno)
    assert r.status_code == 422 and r.json()["error"] == "voz_deshabilitada"
    assert not (entorno.raiz / EPH).exists()


async def test_un_fallo_a_mitad_de_varios_ficheros_borra_lo_de_esa_peticion(
    entorno: Entorno, monkeypatch: pytest.MonkeyPatch
) -> None:
    # un fichero de una petición anterior del mismo chat se conserva
    await entorno.turno_multipart([("files[]", ("previo.txt", b"p", "text/plain"))])
    previos = {p.name for p in (entorno.raiz / EPH).iterdir()}

    original = AlmacenEfimero.guardar
    llamadas = 0

    async def a_medias(self: AlmacenEfimero, **kw: Any) -> Any:
        nonlocal llamadas
        llamadas += 1
        if llamadas == 2:
            raise ErrorApi(500, "adjunto_no_guardado", "No se pudo guardar el adjunto.")
        return await original(self, **kw)

    monkeypatch.setattr(AlmacenEfimero, "guardar", a_medias)
    r = await entorno.turno_multipart(
        [
            ("files[]", ("a.txt", b"uno", "text/plain")),
            ("files[]", ("b.txt", b"dos", "text/plain")),
        ]
    )
    assert r.status_code == 500
    assert {p.name for p in (entorno.raiz / EPH).iterdir()} == previos


async def test_la_carpeta_nueva_de_una_peticion_fallida_se_borra_entera(
    entorno: Entorno, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = AlmacenEfimero.guardar
    llamadas = 0

    async def a_medias(self: AlmacenEfimero, **kw: Any) -> Any:
        nonlocal llamadas
        llamadas += 1
        if llamadas == 2:
            raise ErrorApi(500, "adjunto_no_guardado", "No se pudo guardar el adjunto.")
        return await original(self, **kw)

    monkeypatch.setattr(AlmacenEfimero, "guardar", a_medias)
    r = await entorno.turno_multipart(
        [
            ("files[]", ("a.txt", b"uno", "text/plain")),
            ("files[]", ("b.txt", b"dos", "text/plain")),
        ]
    )
    assert r.status_code == 500
    assert not (entorno.raiz / EPH).exists()


# --- symlink en el camino -------------------------------------------------------------


def _gateway_enlazado(entorno: Entorno, tmp_path: Path) -> Path:
    afuera = tmp_path / "afuera"
    victima = afuera / "efimeras" / EPH
    victima.mkdir(parents=True)
    (victima / ".dueno").write_text("marta")
    (victima / "valioso.txt").write_text("no me borres")
    (entorno.workspace / "gateway").symlink_to(afuera, target_is_directory=True)
    return victima


async def test_delete_con_gateway_symlink_no_borra_el_destino(
    entorno: Entorno, tmp_path: Path
) -> None:
    victima = _gateway_enlazado(entorno, tmp_path)
    r = await entorno.http.delete(f"/v1/ephemeral/{EPH}", headers=entorno.headers)
    assert r.status_code == 404
    assert (victima / "valioso.txt").read_text() == "no me borres"


async def test_el_barrido_con_gateway_symlink_no_borra_el_destino(
    entorno: Entorno, tmp_path: Path
) -> None:
    victima = _gateway_enlazado(entorno, tmp_path)
    os.utime(victima, (0, 0))
    borrados = await AlmacenEfimero().barrer([str(entorno.workspace)], ttl_horas=24)
    assert borrados == 0
    assert (victima / "valioso.txt").is_file()


async def test_subir_con_gateway_symlink_se_rechaza_sin_escribir(
    entorno: Entorno, tmp_path: Path
) -> None:
    victima = _gateway_enlazado(entorno, tmp_path)
    r = await entorno.turno_multipart([("files[]", ("a.txt", b"uno", "text/plain"))])
    assert r.status_code == 422
    assert sorted(p.name for p in victima.iterdir()) == [".dueno", "valioso.txt"]


# --- nombre en disco acotado ----------------------------------------------------------


async def test_el_nombre_en_disco_no_pasa_de_200_bytes(entorno: Entorno) -> None:
    nombre = "ñ" * 120 + ".pdf"
    r = await entorno.turno_multipart([("files[]", (nombre, b"%PDF", "application/pdf"))])
    assert r.status_code == 200
    guardados = [p for p in (entorno.raiz / EPH).iterdir() if not p.name.startswith(".")]
    assert len(guardados) == 1
    assert len(guardados[0].name.encode("utf-8")) <= 200
    assert guardados[0].name.endswith(".pdf")
    assert guardados[0].read_bytes() == b"%PDF"


async def test_el_fallo_del_turno_loguea_solo_la_clase_a_info_y_la_traza_a_debug(
    entorno: Entorno, caplog: pytest.LogCaptureFixture
) -> None:
    entorno.run_agent.error = RuntimeError("texto-del-provider-con-contenido")

    caplog.set_level(logging.INFO)
    await entorno.turno()
    info = "\n".join(r.getMessage() + (r.exc_text or "") for r in caplog.records)
    assert "RuntimeError" in info
    assert "texto-del-provider" not in info
    assert all(r.exc_info is None for r in caplog.records if r.levelno >= logging.INFO)

    caplog.clear()
    caplog.set_level(logging.DEBUG)
    await entorno.turno()
    assert any(
        r.exc_info is not None and "texto-del-provider" in str(r.exc_info[1])
        for r in caplog.records
        if r.levelno == logging.DEBUG
    )


# --- las rutas del servidor no salen hacia la app -----------------------------------


def _adjunto_en_disco(entorno: Entorno) -> Path:
    (ruta,) = [p for p in (entorno.raiz / EPH).iterdir() if not p.name.startswith(".")]
    return ruta


async def test_el_final_y_los_intermedios_no_llevan_la_ruta_de_un_adjunto_efimero(
    entorno: Entorno,
) -> None:
    async def pasos(sink: Any) -> None:
        await sink.emit(f"leyendo {_adjunto_en_disco(entorno)}")

    entorno.run_agent.pasos = pasos
    entorno.run_agent.respuesta = "ya lo leí"
    r = await entorno.turno_multipart(
        [("files[]", ("informe.pdf", b"%PDF-1.4", "application/pdf"))], texto="leelo"
    )

    ruta = _adjunto_en_disco(entorno)
    ref = f"file:{ruta.name}"
    assert str(ruta) not in r.text
    eventos = sse(r.text)
    assert [p["text"] for t, p in eventos if t == "turn.intermediate"] == [f"leyendo {ref}"]
    final = eventos[-1][1]
    # el kernel devuelve el mensaje del usuario (con la ruta real) entre los nuevos
    assert final["mensajes_nuevos"][0]["content"] == (
        f"@file informe.pdf (application/pdf) at {ref}\n@caption: leelo"
    )
    # lo que ve el agente sigue siendo la ruta real
    assert str(ruta) in entorno.run_agent.llamadas[0]["user_input"]


async def test_no_incorporados_de_un_efimero_no_lleva_la_ruta(entorno: Entorno) -> None:
    entorno.run_agent.espera = asyncio.Event()
    entorno.run_agent.error = RuntimeError("boom")
    primero = asyncio.create_task(entorno.turno(texto="primero"))
    await asyncio.wait_for(entorno.run_agent.arranco.wait(), 2)
    ack = await entorno.turno_multipart(
        [("files[]", ("informe.pdf", b"%PDF-1.4", "application/pdf"))], texto="tomá"
    )
    assert tipos(ack.text) == ["inflight.ack"]

    entorno.run_agent.espera.set()
    r = await primero

    ruta = _adjunto_en_disco(entorno)
    fallo = sse(r.text)[-1][1]
    assert str(ruta) not in r.text
    assert fallo["no_incorporados"] == (
        f"@file informe.pdf (application/pdf) at file:{ruta.name}\n@caption: tomá"
    )


async def test_un_efimero_sin_adjuntos_sale_igual_que_antes(entorno: Entorno) -> None:
    entorno.run_agent.respuesta = "mirá /tmp/algo.txt"
    r = await entorno.turno(texto="hola /tmp/otro.txt")

    final = sse(r.text)[-1][1]
    assert final["respuesta"] == "mirá /tmp/algo.txt"
    assert final["mensajes_nuevos"][0]["content"] == "hola /tmp/otro.txt"
