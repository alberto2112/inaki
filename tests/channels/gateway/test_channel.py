"""Ciclo de vida del listener: arranque ruidoso, parada idempotente, aviso de bind no local."""

from __future__ import annotations

import asyncio
import logging
import socket
from pathlib import Path

import httpx
import pytest

from inaki.channels.gateway.channel import GatewayChannel
from inaki.channels.gateway.config import GatewayListenerConfig
from tests.channels.gateway.conftest import agente_falso
from tests.conftest import FakeIdentityGate


@pytest.fixture(autouse=True)
def _home(tmp_path: Path):
    from inaki.config.home import set_inaki_home

    set_inaki_home(tmp_path)
    yield
    set_inaki_home(None)


def _puerto_libre() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _canal(port: int, host: str = "127.0.0.1") -> GatewayChannel:
    cfg = GatewayListenerConfig(host=host, port=port)
    return GatewayChannel(cfg, {"dev": agente_falso("dev")}, FakeIdentityGate())


async def test_arranca_sirve_y_para_idempotente() -> None:
    puerto = _puerto_libre()
    canal = _canal(puerto)

    await canal.start()
    try:
        async with httpx.AsyncClient(verify=False) as c:
            r = await c.get(f"https://127.0.0.1:{puerto}/v1/me")
            assert r.status_code == 401
            r = await c.get(f"https://127.0.0.1:{puerto}/admin")
            assert r.status_code == 404
    finally:
        await canal.stop()
        await canal.stop()  # idempotente

    with pytest.raises(httpx.TransportError):
        async with httpx.AsyncClient(verify=False) as c:
            await c.get(f"https://127.0.0.1:{puerto}/v1/me")


async def test_puerto_ocupado_falla_en_start() -> None:
    with socket.socket() as ocupado:
        ocupado.bind(("127.0.0.1", 0))
        ocupado.listen()
        canal = _canal(int(ocupado.getsockname()[1]))

        with pytest.raises(OSError):
            await canal.start()
    await canal.stop()  # stop tras un start fallido tampoco rompe


async def test_stop_sin_start_es_inofensivo() -> None:
    await _canal(_puerto_libre()).stop()


async def test_bind_no_loopback_avisa_de_cf_connecting_ip(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    canal = _canal(_puerto_libre(), host="0.0.0.0")  # noqa: S104
    await canal.start()
    try:
        avisos = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert any("CF-Connecting-IP" in r.getMessage() for r in avisos)
    finally:
        await canal.stop()


async def test_bind_loopback_no_avisa(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    canal = _canal(_puerto_libre())
    await canal.start()
    try:
        assert not any("CF-Connecting-IP" in r.getMessage() for r in caplog.records)
    finally:
        await canal.stop()


async def test_stop_avisa_server_restarting_y_cierra_el_sse_sin_colgar_el_apagado(
    tmp_path: Path,
) -> None:
    from inaki.channels.gateway.auth import hash_token
    from inaki.kernel.domain.identity import Rol, UsuarioResuelto

    puerto = _puerto_libre()
    gate = FakeIdentityGate()
    cfg = GatewayListenerConfig(host="127.0.0.1", port=puerto, sse_heartbeat_seconds=1)
    canal = GatewayChannel(cfg, {"dev": agente_falso("dev")}, gate)
    await canal.start()
    marta = UsuarioResuelto(usuario_id="marta", nombre="Marta", rol=Rol.OPERADOR, agentes=None)
    await canal._store.crear("d1", "Pixel", hash_token("tok"))  # noqa: SLF001
    gate.registrar("gateway", "d1", marta)

    lineas: list[str] = []
    async with httpx.AsyncClient(timeout=10, verify=False) as c:
        async with c.stream(
            "GET",
            f"https://127.0.0.1:{puerto}/v1/events",
            headers={"Authorization": "Bearer tok"},
        ) as r:
            assert r.status_code == 200
            await canal.hub.publicar("marta", "turn.started", {"session_id": "s1"}, False)
            parada = asyncio.create_task(canal.stop())
            async for linea in r.aiter_lines():
                lineas.append(linea)
            await asyncio.wait_for(parada, timeout=10)

    assert "event: turn.started" in lineas
    assert "event: server.restarting" in lineas
    assert not any(linea.startswith("id:") for linea in lineas)


async def test_start_purga_los_eventos_vencidos_y_stop_cancela_la_purga(tmp_path: Path) -> None:
    from datetime import datetime, timedelta, timezone

    cfg = GatewayListenerConfig(host="127.0.0.1", port=_puerto_libre(), event_retention_hours=1)
    canal = GatewayChannel(cfg, {"dev": agente_falso("dev")}, FakeIdentityGate())
    viejo = datetime.now(timezone.utc) - timedelta(hours=5)
    await canal._sesiones.agregar_evento("marta", "session.created", {}, viejo)  # noqa: SLF001

    await canal.start()
    try:
        for _ in range(100):  # la purga inicial corre en una tarea de fondo
            if not await canal._sesiones.eventos_desde("marta", 0):  # noqa: SLF001
                break
            await asyncio.sleep(0.02)
        assert await canal._sesiones.eventos_desde("marta", 0) == []  # noqa: SLF001
    finally:
        await canal.stop()
    assert canal._purga is None  # noqa: SLF001


async def test_stop_drena_el_turno_en_vuelo_antes_de_cerrar_los_flujos(
    tmp_path: Path, historial
) -> None:
    """Contrato de ``IChannel.stop``: la respuesta que se le debe al usuario sale antes."""
    from inaki.agents.scope_registry import InMemoryScopeRegistryAdapter
    from inaki.kernel.conversation_history import ConversationHistory
    from inaki.kernel.domain.identity import Rol, UsuarioResuelto

    liberar = asyncio.Event()
    arranco = asyncio.Event()

    class _RunAgent:
        async def execute(self, **kw: object) -> str:
            arranco.set()
            await liberar.wait()
            return "respuesta tardía"

    agente = agente_falso(
        "dev",
        historial,
        run_agent=_RunAgent(),
        scope_registry=InMemoryScopeRegistryAdapter(),
        history=ConversationHistory(historial, "dev"),
    )
    canal = GatewayChannel(
        GatewayListenerConfig(port=_puerto_libre()),
        {"dev": agente},  # type: ignore[dict-item]
        FakeIdentityGate(),
        espera_drenaje=5.0,
    )
    marta = UsuarioResuelto(usuario_id="marta", nombre="Marta", rol=Rol.OPERADOR, agentes=None)
    sesion = await canal.entrega._servicio.crear("marta", "dev")
    await canal.turnos.iniciar(marta, sesion, "hola")
    await asyncio.wait_for(arranco.wait(), 2)

    asyncio.get_running_loop().call_later(0.05, liberar.set)
    await canal.stop()

    eventos = await canal._sesiones.eventos_desde("marta", 0)
    assert [e.tipo for e in eventos][-2:] == ["message.created", "turn.finished"]
    assert eventos[-2].payload["message"]["content"] == "respuesta tardía"


async def test_stop_cancela_los_turnos_efimeros_y_el_barrido() -> None:
    """``stop()`` drena los efímeros (cancelando los que no terminan) y para el barrido."""
    entrada = asyncio.Event()
    liberar = asyncio.Event()

    class _Agente:
        async def execute_inyectado(self, **_: object) -> object:
            entrada.set()
            await liberar.wait()
            raise AssertionError("no debió terminar")

    from tests.channels.gateway.test_efimeros import MARTA

    cfg = GatewayListenerConfig(host="127.0.0.1", port=_puerto_libre())
    canal = GatewayChannel(
        cfg,
        {"dev": agente_falso("dev", run_agent=_Agente())},
        FakeIdentityGate(),  # type: ignore[arg-type]
    )
    await canal.start()
    assert canal._barrido is not None and not canal._barrido.done()
    barrido = canal._barrido

    flujo = await canal.efimeros.iniciar(
        MARTA, "dev", "eph-0123456789", historial=[], estado=None, tamano_datos=2, texto="hola"
    )
    eventos: list[str] = []

    async def leer() -> None:
        async for trozo in flujo:
            eventos.append(trozo)

    lector = asyncio.create_task(leer())
    await asyncio.wait_for(entrada.wait(), 2)

    canal._espera_drenaje = 0.05
    await canal.stop()
    await asyncio.wait_for(lector, 2)
    await canal.stop()  # idempotente

    assert barrido.done()
    assert any("turn.failed" in e and "cancelado" in e for e in eventos)


async def test_stop_drena_persistentes_y_efimeros_a_la_vez() -> None:
    """El peor caso de ``stop()`` es UNA espera de drenaje, no la suma de las dos."""
    arrancaron: list[str] = []
    ambos = asyncio.Event()

    def _falso(nombre: str):
        async def drenar(_: float) -> None:
            arrancaron.append(nombre)
            if len(arrancaron) == 2:
                ambos.set()
            await asyncio.wait_for(ambos.wait(), 1)  # solo sale si el otro también arrancó

        return drenar

    canal = _canal(_puerto_libre())
    canal.turnos.drenar = _falso("turnos")  # type: ignore[method-assign]
    canal.efimeros.drenar = _falso("efimeros")  # type: ignore[method-assign]
    await canal.start()
    await canal.stop()
    assert sorted(arrancaron) == ["efimeros", "turnos"]


async def test_sirve_tls_con_el_certificado_del_home_y_lo_conserva_al_reiniciar(
    tmp_path: Path,
) -> None:
    import ssl

    from cryptography import x509

    from inaki.channels.gateway.tls import cargar_certificado, pin

    puerto = _puerto_libre()
    canal = _canal(puerto)
    await canal.start()
    try:
        servido = await asyncio.to_thread(ssl.get_server_certificate, ("127.0.0.1", puerto))
    finally:
        await canal.stop()
    guardado = cargar_certificado(tmp_path / "data" / "gateway_tls")
    assert guardado is not None
    assert pin(x509.load_pem_x509_certificate(servido.encode())) == pin(guardado)

    canal = _canal(puerto)
    await canal.start()
    try:
        otra_vez = await asyncio.to_thread(ssl.get_server_certificate, ("127.0.0.1", puerto))
    finally:
        await canal.stop()
    assert otra_vez == servido


async def test_en_claro_no_se_atiende() -> None:
    puerto = _puerto_libre()
    canal = _canal(puerto)
    await canal.start()
    try:
        with pytest.raises(httpx.TransportError):
            async with httpx.AsyncClient() as c:
                await c.get(f"http://127.0.0.1:{puerto}/v1/me")
    finally:
        await canal.stop()


async def _dos_peticiones_con_cf_distinta(host: str) -> int:
    """Status de la 2.ª petición desde el mismo socket con otra ``CF-Connecting-IP``."""
    puerto = _puerto_libre()
    cfg = GatewayListenerConfig(host=host, port=puerto, rate_limit_per_minute=1)
    canal = GatewayChannel(cfg, {"dev": agente_falso("dev")}, FakeIdentityGate())
    await canal.start()
    try:
        async with httpx.AsyncClient(verify=False) as c:
            url = f"https://127.0.0.1:{puerto}/v1/me"
            await c.get(url, headers={"CF-Connecting-IP": "203.0.113.1"})
            r = await c.get(url, headers={"CF-Connecting-IP": "203.0.113.2"})
            return r.status_code
    finally:
        await canal.stop()


async def test_en_interfaz_publica_el_rate_limit_usa_la_ip_del_socket() -> None:
    assert await _dos_peticiones_con_cf_distinta("0.0.0.0") == 429  # noqa: S104


async def test_en_loopback_el_rate_limit_confia_en_cf_connecting_ip() -> None:
    assert await _dos_peticiones_con_cf_distinta("127.0.0.1") == 401


async def test_stop_no_corta_una_descarga_en_curso() -> None:
    from starlette.responses import StreamingResponse

    puerto = _puerto_libre()
    canal = _canal(puerto)
    trozo, trozos = b"x" * 65536, 30

    async def _lento():  # ~2 s: más que la gracia de cierre
        for _ in range(trozos):
            yield trozo
            await asyncio.sleep(0.07)

    canal._app.add_api_route(  # noqa: SLF001
        "/v1/lento", lambda: StreamingResponse(_lento()), methods=["GET"]
    )
    await canal.start()
    recibido = 0
    parada: asyncio.Task[None] | None = None
    try:
        async with httpx.AsyncClient(verify=False, timeout=20) as c:
            async with c.stream("GET", f"https://127.0.0.1:{puerto}/v1/lento") as r:
                async for bloque in r.aiter_bytes():
                    recibido += len(bloque)
                    if parada is None:
                        parada = asyncio.create_task(canal.stop())
    finally:
        if parada is not None:
            await parada
        await canal.stop()

    assert recibido == len(trozo) * trozos


async def test_en_interfaz_publica_uvicorn_no_lee_cabeceras_de_proxy() -> None:
    canal = _canal(_puerto_libre(), host="0.0.0.0")  # noqa: S104
    await canal.start()
    try:
        assert canal._server is not None  # noqa: SLF001
        assert canal._server.config.proxy_headers is False  # noqa: SLF001
    finally:
        await canal.stop()
