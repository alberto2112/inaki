"""Tools de dispositivo (contrato de la app, S1-S6): anuncio, ``device.tool_call`` a UN
dispositivo, respuesta con 204/404/409, timeouts, ``device_unavailable`` y las tools proxy."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from inaki.channels.gateway.app import create_app
from inaki.channels.gateway.dispositivos import (
    CentralDeDispositivos,
    LlamadaDesconocidaError,
    LlamadaResueltaError,
    RespuestaDeDispositivo,
)
from inaki.channels.gateway.hub import HubEventos
from inaki.channels.gateway.sesiones import SqliteSesiones
from inaki.channels.gateway.store import SqliteDispositivos
from inaki.channels.gateway.tools_dispositivo import (
    FindContactTool,
    GetLocationTool,
    NotifyTool,
    SendSmsTool,
    construir_tools_de_dispositivo,
)
from inaki.kernel.domain.identity import Rol, UsuarioResuelto
from inaki.shared.channel_context import TurnScope
from inaki.shared.identity import CANAL_USUARIO, IdentityScope
from tests.channels.gateway.conftest import agente_falso, vincular_async
from tests.conftest import FakeIdentityGate

MARTA = UsuarioResuelto(usuario_id="marta", nombre="Marta", rol=Rol.OPERADOR, agentes=None)


async def _vigente() -> bool:
    return True


def _hub(tmp_path: Path) -> HubEventos:
    return HubEventos(SqliteSesiones(tmp_path / "gateway.db"), retencion_horas=72)


class Telefono:
    """Un flujo SSE abierto de un dispositivo: lee los ``device.tool_call`` que le llegan."""

    def __init__(self, hub: HubEventos, usuario_id: str, device_id: str) -> None:
        self.device_id = device_id
        self.flujo = hub.abrir_flujo(usuario_id, None, _vigente, 30, device_id=device_id)

    async def siguiente_llamada(self, timeout: float = 1.0) -> dict[str, Any]:
        chunk = await asyncio.wait_for(self.flujo.__anext__(), timeout)
        lineas = dict(linea.split(": ", 1) for linea in chunk.strip().split("\n"))
        assert lineas["event"] == "device.tool_call"
        assert "id" not in lineas  # transitorio: sin id
        return dict(json.loads(lineas["data"]))

    async def nada(self, timeout: float = 0.05) -> bool:
        try:
            await asyncio.wait_for(self.flujo.__anext__(), timeout)
        except TimeoutError:
            return True
        return False

    async def cerrar(self) -> None:
        await self.flujo.aclose()


# --- hub -------------------------------------------------------------------------------


async def test_un_evento_de_dispositivo_llega_solo_a_los_flujos_de_ese_dispositivo(
    tmp_path: Path,
) -> None:
    hub = _hub(tmp_path)
    tel_a, tel_b = Telefono(hub, "marta", "a"), Telefono(hub, "marta", "b")
    tel_luis = Telefono(hub, "luis", "a")

    entregados = hub.publicar_a_dispositivo("marta", "a", "device.tool_call", {"call_id": "x"})

    assert entregados == 1
    assert (await tel_a.siguiente_llamada())["call_id"] == "x"
    assert await tel_b.nada()
    assert await tel_luis.nada()


async def test_device_tool_call_no_se_reparte_por_usuario(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        await _hub(tmp_path).publicar("marta", "device.tool_call", {})


async def test_dispositivos_conectados_del_mas_reciente_al_mas_viejo(tmp_path: Path) -> None:
    hub = _hub(tmp_path)
    viejo, nuevo = Telefono(hub, "marta", "viejo"), Telefono(hub, "marta", "nuevo")
    Telefono(hub, "marta", "viejo")  # reconecta: ahora es el más reciente

    assert hub.dispositivos_conectados("marta") == ["viejo", "nuevo"]
    await viejo.cerrar()
    await nuevo.cerrar()


# --- central ---------------------------------------------------------------------------


async def test_sin_dispositivo_disponible_devuelve_device_unavailable_al_instante(
    tmp_path: Path,
) -> None:
    hub = _hub(tmp_path)
    central = CentralDeDispositivos(hub)
    central.anunciar("a", ["notify"])  # anunciado pero sin flujo abierto
    Telefono(hub, "marta", "b")  # flujo abierto pero sin la tool

    respuesta = await asyncio.wait_for(central.llamar("marta", "notify", {}), 0.5)

    assert (respuesta.ok, respuesta.error) == (False, "device_unavailable")
    assert central.en_vuelo() == 0


async def test_el_destino_es_el_conectado_mas_reciente_con_la_tool_habilitada(
    tmp_path: Path,
) -> None:
    hub = _hub(tmp_path)
    central = CentralDeDispositivos(hub)
    central.anunciar("viejo", ["notify"])
    central.anunciar("nuevo", ["notify"])
    central.anunciar("sin_tool", ["get_location"])
    viejo = Telefono(hub, "marta", "viejo")
    nuevo = Telefono(hub, "marta", "nuevo")
    sin_tool = Telefono(hub, "marta", "sin_tool")

    tarea = asyncio.create_task(central.llamar("marta", "notify", {"title": "t", "text": "x"}))
    llamada = await nuevo.siguiente_llamada()
    central.resolver("nuevo", llamada["call_id"], RespuestaDeDispositivo(True, {"shown": True}))

    assert await tarea == RespuestaDeDispositivo(ok=True, resultado={"shown": True})
    assert llamada["tool"] == "notify"
    assert llamada["args"] == {"title": "t", "text": "x"}
    assert datetime.fromisoformat(llamada["expira"].replace("Z", "+00:00")).tzinfo is not None
    assert await viejo.nada()
    assert await sin_tool.nada()


async def test_el_anuncio_pisa_el_anterior_e_ignora_nombres_desconocidos(tmp_path: Path) -> None:
    central = CentralDeDispositivos(_hub(tmp_path))

    assert central.anunciar("a", ["send_sms", "notify", "teletransportar"]) == [
        "notify",
        "send_sms",
    ]
    assert central.anunciar("a", ["get_location"]) == ["get_location"]
    assert central.anunciadas("a") == {"get_location"}


@pytest.mark.parametrize(
    ("tool", "segundos"),
    [("notify", 30.0), ("get_location", 30.0), ("send_sms", 120.0), ("find_contact", 30.0)],
)
def test_timeouts_del_contrato(tool: str, segundos: float) -> None:
    from inaki.channels.gateway.dispositivos import TIMEOUTS_SEGUNDOS

    assert TIMEOUTS_SEGUNDOS[tool] == segundos


async def test_sin_respuesta_a_tiempo_es_device_timeout_y_la_tardia_es_desconocida(
    tmp_path: Path,
) -> None:
    hub = _hub(tmp_path)
    central = CentralDeDispositivos(hub, timeouts={"notify": 0.05})
    central.anunciar("a", ["notify"])
    tel = Telefono(hub, "marta", "a")

    tarea = asyncio.create_task(central.llamar("marta", "notify", {}))
    llamada = await tel.siguiente_llamada()
    respuesta = await tarea

    assert respuesta.error == "device_timeout"
    with pytest.raises(LlamadaDesconocidaError):
        central.resolver("a", llamada["call_id"], RespuestaDeDispositivo(True, {"shown": True}))


async def test_otro_dispositivo_no_puede_responder_y_una_segunda_respuesta_es_resuelta(
    tmp_path: Path,
) -> None:
    hub = _hub(tmp_path)
    central = CentralDeDispositivos(hub)
    central.anunciar("a", ["get_location"])
    tel = Telefono(hub, "marta", "a")

    tarea = asyncio.create_task(central.llamar("marta", "get_location", {}))
    call_id = (await tel.siguiente_llamada())["call_id"]
    with pytest.raises(LlamadaDesconocidaError):
        central.resolver("intruso", call_id, RespuestaDeDispositivo(True, {"lat": 0}))
    with pytest.raises(LlamadaDesconocidaError):
        central.resolver("a", "no-existe", RespuestaDeDispositivo(True, {"lat": 0}))
    central.resolver("a", call_id, RespuestaDeDispositivo.fallo("permission_denied"))
    with pytest.raises(LlamadaResueltaError):
        central.resolver("a", call_id, RespuestaDeDispositivo(True, {"lat": 0}))

    assert (await tarea).error == "permission_denied"


async def test_un_turno_cancelado_no_deja_la_llamada_pendiente(tmp_path: Path) -> None:
    hub = _hub(tmp_path)
    central = CentralDeDispositivos(hub)
    central.anunciar("a", ["notify"])
    tel = Telefono(hub, "marta", "a")

    tarea = asyncio.create_task(central.llamar("marta", "notify", {}))
    call_id = (await tel.siguiente_llamada())["call_id"]
    tarea.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tarea

    assert central.en_vuelo() == 0
    with pytest.raises(LlamadaDesconocidaError):
        central.resolver("a", call_id, RespuestaDeDispositivo(True, {"shown": True}))


# --- rutas -----------------------------------------------------------------------------


@pytest.fixture
async def http(
    tmp_path: Path,
) -> AsyncIterator[tuple[httpx.AsyncClient, Any, dict[str, dict[str, str]]]]:
    store = SqliteDispositivos(tmp_path / "gateway.db")
    await store.ensure_schema()
    gate = FakeIdentityGate()
    app = create_app(
        store=store,
        identity_gate=gate,
        agentes={"dev": agente_falso("dev")},
        rate_limit_per_minute=1000,
    )
    await app.state.sesiones.ensure_schema()
    cabeceras = {
        "a": await vincular_async(store, gate, MARTA, "a", "tok-a"),
        "b": await vincular_async(store, gate, MARTA, "b", "tok-b"),
    }
    transporte = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transporte, base_url="https://t") as cliente:
        yield cliente, app, cabeceras


async def test_put_device_tools_devuelve_lo_aceptado_y_lo_guarda_por_dispositivo(
    http: tuple[httpx.AsyncClient, Any, dict[str, dict[str, str]]],
) -> None:
    cliente, app, h = http

    r = await cliente.put(
        "/v1/device/tools", json={"tools": ["notify", "send_sms", "otra"]}, headers=h["a"]
    )

    assert r.status_code == 200
    assert r.json() == {"tools": ["notify", "send_sms"], "shared_with_operators": False}
    assert app.state.dispositivos.anunciadas("a") == {"notify", "send_sms"}
    assert app.state.dispositivos.anunciadas("b") == frozenset()


async def test_las_rutas_de_dispositivo_exigen_bearer(
    http: tuple[httpx.AsyncClient, Any, dict[str, dict[str, str]]],
) -> None:
    cliente, _, _ = http

    r1 = await cliente.put("/v1/device/tools", json={"tools": []})
    r2 = await cliente.post("/v1/device/tool-calls/x", json={"estado": "ok", "resultado": {}})

    assert (r1.status_code, r2.status_code) == (401, 401)


async def test_post_tool_call_204_404_otro_dispositivo_y_409_duplicado(
    http: tuple[httpx.AsyncClient, Any, dict[str, dict[str, str]]],
) -> None:
    cliente, app, h = http
    central: CentralDeDispositivos = app.state.dispositivos
    await cliente.put("/v1/device/tools", json={"tools": ["notify"]}, headers=h["a"])
    tel = Telefono(app.state.hub, "marta", "a")

    tarea = asyncio.create_task(central.llamar("marta", "notify", {"title": "t", "text": "x"}))
    call_id = (await tel.siguiente_llamada())["call_id"]
    cuerpo = {"estado": "ok", "resultado": {"shown": True}}

    otro = await cliente.post(f"/v1/device/tool-calls/{call_id}", json=cuerpo, headers=h["b"])
    ok = await cliente.post(f"/v1/device/tool-calls/{call_id}", json=cuerpo, headers=h["a"])
    dup = await cliente.post(f"/v1/device/tool-calls/{call_id}", json=cuerpo, headers=h["a"])
    nada = await cliente.post("/v1/device/tool-calls/zzz", json=cuerpo, headers=h["a"])

    assert otro.status_code == 404 and otro.json()["error"] == "llamada_desconocida"
    assert ok.status_code == 204 and ok.content == b""
    assert dup.status_code == 409 and dup.json()["error"] == "llamada_resuelta"
    assert nada.status_code == 404 and set(nada.json()) == {"error", "detalle"}
    assert await tarea == RespuestaDeDispositivo(ok=True, resultado={"shown": True})


async def test_post_tool_call_de_error_llega_con_clase_y_detalle(
    http: tuple[httpx.AsyncClient, Any, dict[str, dict[str, str]]],
) -> None:
    cliente, app, h = http
    central: CentralDeDispositivos = app.state.dispositivos
    central.anunciar("a", ["send_sms"])
    tel = Telefono(app.state.hub, "marta", "a")

    tarea = asyncio.create_task(central.llamar("marta", "send_sms", {"to": ["1"], "text": "x"}))
    call_id = (await tel.siguiente_llamada())["call_id"]
    r = await cliente.post(
        f"/v1/device/tool-calls/{call_id}",
        json={"estado": "error", "error": "rejected_by_user", "detalle": "no"},
        headers=h["a"],
    )

    assert r.status_code == 204
    assert await tarea == RespuestaDeDispositivo.fallo("rejected_by_user", "no")


@pytest.mark.parametrize(
    "cuerpo",
    [
        {"estado": "ok"},
        {"estado": "error"},
        {"estado": "quizas", "resultado": {}},
        {"estado": "ok", "resultado": {}, "extra": 1},
    ],
)
async def test_post_tool_call_con_cuerpo_incoherente_es_422(
    http: tuple[httpx.AsyncClient, Any, dict[str, dict[str, str]]], cuerpo: dict[str, Any]
) -> None:
    cliente, _, h = http

    r = await cliente.post("/v1/device/tool-calls/x", json=cuerpo, headers=h["a"])

    assert r.status_code == 422
    assert r.json()["error"] == "solicitud_invalida"


def test_la_ruta_events_abre_el_flujo_con_el_device_id(
    hacer_cliente: Callable[..., TestClient],
    store: SqliteDispositivos,
    fake_identity_gate: FakeIdentityGate,
    marta: UsuarioResuelto,
) -> None:
    from tests.channels.gateway.conftest import vincular

    cliente = hacer_cliente()
    asyncio.run(store.ensure_schema())
    h = vincular(store, fake_identity_gate, marta, "tel-1", "tok-1")
    hub = cliente.app.state.hub  # type: ignore[attr-defined]
    llamadas: list[dict[str, object]] = []
    original = hub.abrir_flujo

    def espia(*args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        llamadas.append(dict(kwargs))
        return original(*args, **kwargs)

    hub.abrir_flujo = espia
    asyncio.run(hub.cerrar())  # el flujo termina enseguida: no cuelga el test
    with cliente.stream("GET", "/v1/events", headers=h):
        pass

    assert llamadas[-1]["device_id"] == "tel-1"


# --- tools proxy -----------------------------------------------------------------------


class CentralFalsa:
    def __init__(self, respuesta: RespuestaDeDispositivo) -> None:
        self.respuesta = respuesta
        self.llamadas: list[tuple[str, str, dict[str, Any]]] = []

    async def llamar(
        self, usuario_id: str, tool: str, args: dict[str, Any]
    ) -> RespuestaDeDispositivo:
        self.llamadas.append((usuario_id, tool, args))
        return self.respuesta


def _scope_de(usuario: str | None) -> Callable[[], TurnScope | None]:
    identidad = IdentityScope(CANAL_USUARIO, usuario) if usuario else None
    return lambda: TurnScope("gateway", "sesion", identidad)


def test_las_tools_de_dispositivo_con_sus_schemas() -> None:
    tools = {
        t.name: t
        for t in construir_tools_de_dispositivo(
            get_central=lambda: None, get_turn_scope=_scope_de(None)
        )
    }

    assert set(tools) == {"notify", "get_location", "send_sms", "find_contact"}
    assert tools["notify"].parameters_schema["required"] == ["title", "text"]
    assert set(tools["get_location"].parameters_schema["properties"]) == {"owner"}
    to = tools["send_sms"].parameters_schema["properties"]["to"]
    assert (to["type"], to["minItems"], to["maxItems"]) == ("array", 1, 20)
    assert tools["find_contact"].parameters_schema["required"] == ["query"]
    assert "find_contact" in tools["send_sms"].description


async def test_la_tool_llama_al_telefono_del_usuario_del_turno() -> None:
    central = CentralFalsa(RespuestaDeDispositivo(True, {"lat": 40.4, "lon": -3.7}))
    tool = GetLocationTool(get_central=lambda: central, get_turn_scope=_scope_de("marta"))  # type: ignore[arg-type,return-value]

    resultado = await tool.execute()

    assert resultado.success
    assert json.loads(resultado.output) == {"lat": 40.4, "lon": -3.7}
    assert central.llamadas == [("marta", "get_location", {})]


async def test_sin_usuario_vinculado_la_tool_es_device_unavailable_sin_llamar() -> None:
    central = CentralFalsa(RespuestaDeDispositivo(True, {}))
    grupo = lambda: TurnScope("telegram", "-100", IdentityScope("telegram", "-100"))  # noqa: E731
    for scope in (_scope_de(None), grupo, lambda: None):
        tool = NotifyTool(get_central=lambda: central, get_turn_scope=scope)  # type: ignore[arg-type,return-value]
        resultado = await tool.execute(title="t", text="x")
        assert (resultado.success, resultado.error) == (False, "device_unavailable")
    assert central.llamadas == []


async def test_sin_canal_la_tool_es_device_unavailable() -> None:
    tool = NotifyTool(get_central=lambda: None, get_turn_scope=_scope_de("marta"))

    resultado = await tool.execute(title="t", text="x")

    assert (resultado.success, resultado.error) == (False, "device_unavailable")


async def test_un_error_del_telefono_llega_al_modelo_con_clase_y_detalle() -> None:
    central = CentralFalsa(RespuestaDeDispositivo.fallo("device_timeout", "120 s"))
    tool = SendSmsTool(get_central=lambda: central, get_turn_scope=_scope_de("marta"))  # type: ignore[arg-type,return-value]

    resultado = await tool.execute(to=["+34600000000"], text="hola")

    assert not resultado.success
    assert resultado.error == "device_timeout"
    assert resultado.retryable is False  # el SMS pudo salir: reintentar lo duplicaría
    assert json.loads(resultado.output) == {"error": "device_timeout", "detalle": "120 s"}


async def test_confirmation_timeout_llega_al_modelo_y_no_se_reintenta_solo() -> None:
    central = CentralFalsa(RespuestaDeDispositivo.fallo("confirmation_timeout", "no answer"))
    tool = SendSmsTool(get_central=lambda: central, get_turn_scope=_scope_de("marta"))  # type: ignore[arg-type,return-value]

    resultado = await tool.execute(to=["+34600000000"], text="hola")

    assert (resultado.success, resultado.error, resultado.retryable) == (False, "confirmation_timeout", False)
    assert json.loads(resultado.output) == {"error": "confirmation_timeout", "detalle": "no answer"}
    assert "confirmation_timeout" in SendSmsTool.description


@pytest.mark.parametrize(
    "kwargs",
    [
        {"to": [], "text": "hola"},
        {"to": [str(i) for i in range(21)], "text": "hola"},
        {"to": ["1", ""], "text": "hola"},
        {"to": ["1"], "text": "  "},
        {"text": "hola"},
    ],
)
async def test_send_sms_valida_destinatarios_y_texto_sin_llamar(kwargs: dict[str, Any]) -> None:
    central = CentralFalsa(RespuestaDeDispositivo(True, {}))
    tool = SendSmsTool(get_central=lambda: central, get_turn_scope=_scope_de("marta"))  # type: ignore[arg-type,return-value]

    resultado = await tool.execute(**kwargs)

    assert resultado.error == "invalid_args"
    assert central.llamadas == []


async def test_send_sms_viaja_con_la_lista_de_destinatarios() -> None:
    central = CentralFalsa(RespuestaDeDispositivo(True, {"results": []}))
    tool = SendSmsTool(get_central=lambda: central, get_turn_scope=_scope_de("marta"))  # type: ignore[arg-type,return-value]

    await tool.execute(to=[" +34600000000", "611"], text="hola")

    assert central.llamadas == [
        ("marta", "send_sms", {"to": ["+34600000000", "611"], "text": "hola"})
    ]


async def test_find_contact_viaja_con_la_consulta_y_devuelve_los_contactos() -> None:
    contactos = {"contacts": [{"name": "Isabelle Martin", "numbers": ["+34600111222"]}]}
    central = CentralFalsa(RespuestaDeDispositivo(True, contactos))
    tool = FindContactTool(get_central=lambda: central, get_turn_scope=_scope_de("marta"))  # type: ignore[arg-type,return-value]

    resultado = await tool.execute(query="  isabelle ")

    assert resultado.success
    assert json.loads(resultado.output) == contactos
    assert central.llamadas == [("marta", "find_contact", {"query": "isabelle"})]


@pytest.mark.parametrize("kwargs", [{}, {"query": "  "}, {"query": 3}])
async def test_find_contact_sin_consulta_es_invalid_args_sin_llamar(kwargs: dict[str, Any]) -> None:
    central = CentralFalsa(RespuestaDeDispositivo(True, {}))
    tool = FindContactTool(get_central=lambda: central, get_turn_scope=_scope_de("marta"))  # type: ignore[arg-type,return-value]

    resultado = await tool.execute(**kwargs)

    assert resultado.error == "invalid_args"
    assert central.llamadas == []


@pytest.mark.parametrize(
    ("error", "reintentable"),
    [("device_timeout", True), ("permission_denied", False), ("tool_disabled", False)],
)
async def test_find_contact_solo_reintenta_el_timeout(error: str, reintentable: bool) -> None:
    central = CentralFalsa(RespuestaDeDispositivo.fallo(error))
    tool = FindContactTool(get_central=lambda: central, get_turn_scope=_scope_de("marta"))  # type: ignore[arg-type,return-value]

    resultado = await tool.execute(query="isabelle")

    assert (resultado.error, resultado.retryable) == (error, reintentable)


async def test_find_contact_anunciada_es_aceptada(tmp_path: Path) -> None:
    central = CentralDeDispositivos(_hub(tmp_path))
    assert central.anunciar("a", ["send_sms", "find_contact"]) == ["find_contact", "send_sms"]


# --- compartir con operadores --------------------------------------------------------------

from datetime import timezone  # noqa: E402

from inaki.channels.gateway.dispositivos import (  # noqa: E402
    ERROR_NO_COMPARTIDO,
    Solicitante,
)
from inaki.identity.domain.usuario import Usuario  # noqa: E402

LUIS = Solicitante(id="luis", nombre="Luis")


async def test_el_anuncio_guarda_si_el_dispositivo_comparte_y_por_defecto_no(
    tmp_path: Path,
) -> None:
    central = CentralDeDispositivos(_hub(tmp_path))

    central.anunciar("a", ["notify"], compartido=True)
    central.anunciar("b", ["notify"])

    assert (central.compartido("a"), central.compartido("b")) == (True, False)
    central.anunciar("a", ["notify"])  # el anuncio es estado completo: pisa también el flag
    assert central.compartido("a") is False


async def test_otro_usuario_solo_llega_a_un_dispositivo_que_comparte_y_lleva_el_solicitante(
    tmp_path: Path,
) -> None:
    hub = _hub(tmp_path)
    central = CentralDeDispositivos(hub)
    central.anunciar("privado", ["get_location"])
    central.anunciar("compartido", ["get_location"], compartido=True)
    tel_compartido = Telefono(hub, "marta", "compartido")
    tel_privado = Telefono(hub, "marta", "privado")  # el más reciente, pero no comparte

    tarea = asyncio.create_task(
        central.llamar("marta", "get_location", {}, solicitante=LUIS)
    )
    llamada = await tel_compartido.siguiente_llamada()

    assert llamada["requested_by"] == {"id": "luis", "name": "Luis"}
    assert await tel_privado.nada()
    central.resolver("compartido", llamada["call_id"], RespuestaDeDispositivo(True, {"lat": 1}))
    assert (await tarea).ok


async def test_la_llamada_propia_no_lleva_requested_by(tmp_path: Path) -> None:
    hub = _hub(tmp_path)
    central = CentralDeDispositivos(hub)
    central.anunciar("a", ["notify"], compartido=True)
    tel = Telefono(hub, "marta", "a")

    tarea = asyncio.create_task(central.llamar("marta", "notify", {"title": "t", "text": "x"}))
    llamada = await tel.siguiente_llamada()

    assert "requested_by" not in llamada
    central.resolver("a", llamada["call_id"], RespuestaDeDispositivo(True, {"shown": True}))
    await tarea


async def test_sin_dispositivo_compartido_otro_usuario_recibe_not_shared(tmp_path: Path) -> None:
    hub = _hub(tmp_path)
    central = CentralDeDispositivos(hub)
    central.anunciar("a", ["get_location"])
    tel = Telefono(hub, "marta", "a")

    respuesta = await central.llamar("marta", "get_location", {}, solicitante=LUIS)

    assert (respuesta.ok, respuesta.error) == (False, ERROR_NO_COMPARTIDO)
    assert await tel.nada()


async def test_sin_ningun_dispositivo_conectado_otro_usuario_recibe_device_unavailable(
    tmp_path: Path,
) -> None:
    central = CentralDeDispositivos(_hub(tmp_path))

    respuesta = await central.llamar("marta", "get_location", {}, solicitante=LUIS)

    assert respuesta.error == "device_unavailable"


async def test_put_device_tools_acepta_y_devuelve_shared_with_operators(
    http: tuple[httpx.AsyncClient, Any, dict[str, dict[str, str]]],
) -> None:
    cliente, app, h = http

    con = await cliente.put(
        "/v1/device/tools",
        json={"tools": ["notify"], "shared_with_operators": True},
        headers=h["a"],
    )
    sin = await cliente.put("/v1/device/tools", json={"tools": ["notify"]}, headers=h["b"])

    assert con.json() == {"tools": ["notify"], "shared_with_operators": True}
    assert sin.json() == {"tools": ["notify"], "shared_with_operators": False}
    assert app.state.dispositivos.compartido("a") is True
    assert app.state.dispositivos.compartido("b") is False


class CentralConSolicitante(CentralFalsa):
    def __init__(self, respuesta: RespuestaDeDispositivo) -> None:
        super().__init__(respuesta)
        self.solicitantes: list[Solicitante | None] = []

    async def llamar(  # type: ignore[override]
        self,
        usuario_id: str,
        tool: str,
        args: dict[str, Any],
        *,
        solicitante: Solicitante | None = None,
    ) -> RespuestaDeDispositivo:
        self.solicitantes.append(solicitante)
        return await super().llamar(usuario_id, tool, args)


class DirectorioFalso:
    def __init__(self, *usuarios: Usuario) -> None:
        self.usuarios = list(usuarios)

    async def listar_usuarios(self) -> list[Usuario]:
        return self.usuarios


def _u(id_: str, nombre: str, rol: Rol = Rol.INVITADO, revocado: bool = False) -> Usuario:
    revocado_en = datetime(2026, 1, 1, tzinfo=timezone.utc) if revocado else None
    return Usuario(id=id_, nombre=nombre, rol=rol, revocado_en=revocado_en)


ALBERTO = _u("alberto", "Alberto Pérez", Rol.OPERADOR)
OPERADORA = _u("marta", "Marta", Rol.OPERADOR)
PADRE = _u("padre", "Papá")


def _location(
    central: CentralFalsa, quien: str, directorio: DirectorioFalso | None
) -> GetLocationTool:
    return GetLocationTool(
        get_central=lambda: central,  # type: ignore[arg-type,return-value]
        get_turn_scope=_scope_de(quien),
        get_directorio=(lambda: directorio) if directorio else None,  # type: ignore[arg-type,return-value]
    )


async def test_un_operador_llama_al_telefono_de_otro_por_su_nombre_sin_tildes_ni_mayusculas() -> None:
    central = CentralConSolicitante(RespuestaDeDispositivo(True, {"lat": 1.0}))
    tool = _location(central, "marta", DirectorioFalso(ALBERTO, OPERADORA, PADRE))

    resultado = await tool.execute(owner="  alberto perez ")

    assert resultado.success
    assert central.llamadas == [("alberto", "get_location", {})]
    assert central.solicitantes == [Solicitante(id="marta", nombre="Marta")]


async def test_el_owner_tambien_se_acepta_por_id() -> None:
    central = CentralConSolicitante(RespuestaDeDispositivo(True, {}))
    tool = _location(central, "marta", DirectorioFalso(ALBERTO, OPERADORA))

    await tool.execute(owner="alberto")

    assert central.llamadas == [("alberto", "get_location", {})]


async def test_un_invitado_no_llega_al_telefono_de_otro() -> None:
    central = CentralConSolicitante(RespuestaDeDispositivo(True, {}))
    tool = _location(central, "padre", DirectorioFalso(ALBERTO, PADRE))

    resultado = await tool.execute(owner="Alberto Pérez")

    assert (resultado.success, resultado.error, resultado.retryable) == (
        False,
        "not_operator",
        False,
    )
    assert central.llamadas == []


async def test_owner_desconocido_o_revocado_es_unknown_owner() -> None:
    central = CentralConSolicitante(RespuestaDeDispositivo(True, {}))
    revocado = _u("ex", "Exa", Rol.OPERADOR, revocado=True)
    tool = _location(central, "marta", DirectorioFalso(OPERADORA, revocado))

    for owner in ("Nadie", "Exa", "ex"):
        resultado = await tool.execute(owner=owner)
        assert resultado.error == "unknown_owner"
    assert central.llamadas == []


async def test_dos_usuarios_con_el_mismo_nombre_es_ambiguous_owner_con_los_candidatos() -> None:
    central = CentralConSolicitante(RespuestaDeDispositivo(True, {}))
    tool = _location(
        central,
        "marta",
        DirectorioFalso(OPERADORA, _u("ana-1", "Ana"), _u("ana-2", "ANA")),
    )

    resultado = await tool.execute(owner="ana")

    assert resultado.error == "ambiguous_owner"
    detalle = json.loads(resultado.output)["detalle"]
    assert "ana-1" in detalle and "ana-2" in detalle
    assert central.llamadas == []


async def test_owner_que_es_el_propio_usuario_es_la_llamada_de_siempre() -> None:
    central = CentralConSolicitante(RespuestaDeDispositivo(True, {}))
    tool = _location(central, "padre", DirectorioFalso(ALBERTO, PADRE))

    resultado = await tool.execute(owner="papá")

    assert resultado.success
    assert central.llamadas == [("padre", "get_location", {})]
    assert central.solicitantes == [None]


async def test_owner_vacio_es_la_llamada_de_siempre() -> None:
    central = CentralConSolicitante(RespuestaDeDispositivo(True, {}))
    tool = _location(central, "padre", None)

    await tool.execute(owner="  ")

    assert central.llamadas == [("padre", "get_location", {})]


async def test_not_shared_llega_al_modelo_sin_reintento() -> None:
    central = CentralConSolicitante(RespuestaDeDispositivo.fallo(ERROR_NO_COMPARTIDO, "x"))
    tool = _location(central, "marta", DirectorioFalso(ALBERTO, OPERADORA))

    resultado = await tool.execute(owner="alberto")

    assert (resultado.error, resultado.retryable) == (ERROR_NO_COMPARTIDO, False)


def test_todas_las_tools_de_dispositivo_aceptan_owner_opcional() -> None:
    for tool in construir_tools_de_dispositivo(
        get_central=lambda: None, get_turn_scope=_scope_de(None)
    ):
        assert tool.parameters_schema["properties"]["owner"]["type"] == "string"
        assert "owner" not in tool.parameters_schema.get("required", [])
        assert "not_shared" in tool.description


@pytest.mark.parametrize("owner", ["Ana", "Nadie", "ana-1"])
async def test_un_invitado_no_averigua_otros_usuarios_por_owner(owner: str) -> None:
    central = CentralConSolicitante(RespuestaDeDispositivo(True, {}))
    tool = _location(
        central, "padre", DirectorioFalso(PADRE, _u("ana-1", "Ana"), _u("ana-2", "Ana"))
    )

    resultado = await tool.execute(owner=owner)

    assert resultado.error == "not_operator"
    assert "ana-" not in resultado.output
    assert central.llamadas == []


async def test_un_operador_revocado_no_llega_al_telefono_de_otro() -> None:
    central = CentralConSolicitante(RespuestaDeDispositivo(True, {}))
    revocada = _u("marta", "Marta", Rol.OPERADOR, revocado=True)
    tool = _location(central, "marta", DirectorioFalso(ALBERTO, revocada))

    resultado = await tool.execute(owner="alberto")

    assert resultado.error == "not_operator"
    assert central.llamadas == []


async def test_un_turno_sin_usuario_con_owner_es_device_unavailable() -> None:
    central = CentralConSolicitante(RespuestaDeDispositivo(True, {}))
    tool = _location(central, None, DirectorioFalso(ALBERTO))  # type: ignore[arg-type]

    resultado = await tool.execute(owner="alberto")

    assert resultado.error == "device_unavailable"
    assert central.llamadas == []


async def test_reanunciar_sin_el_campo_deja_de_compartir(tmp_path: Path) -> None:
    hub = _hub(tmp_path)
    central = CentralDeDispositivos(hub)
    central.anunciar("a", ["get_location"], compartido=True)
    central.anunciar("a", ["get_location"])
    Telefono(hub, "marta", "a")

    respuesta = await central.llamar("marta", "get_location", {}, solicitante=LUIS)

    assert respuesta.error == ERROR_NO_COMPARTIDO
