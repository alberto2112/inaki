"""``GatewayChannel``: el ``IChannel`` que levanta el listener ``/v1`` con uvicorn."""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import socket
from collections.abc import Mapping
from pathlib import Path

import uvicorn

from inaki.channels.gateway.app import create_app
from inaki.channels.gateway.adjuntos_efimeros import AlmacenEfimero
from inaki.channels.gateway.config import GatewayListenerConfig
from inaki.channels.gateway.dispositivos import CentralDeDispositivos
from inaki.channels.gateway.efimeros import GestorEfimeros
from inaki.channels.gateway.entrega import EntregaProactiva
from inaki.channels.gateway.ficheros import AlmacenFicheros, SqliteFicheros
from inaki.channels.gateway.hub import HubEventos
from inaki.channels.gateway.ports import AgenteAlcanzable
from inaki.channels.gateway.servicio import InstruccionesDeSesion, ServicioSesiones
from inaki.channels.gateway.sesiones import SqliteSesiones
from inaki.channels.gateway.store import SqliteDispositivos
from inaki.channels.gateway.tls import asegurar_certificado
from inaki.channels.gateway.turnos import GestorTurnos
from inaki.kernel.ports.channel_port import IChannel
from inaki.kernel.ports.identity_port import IIdentityGate

logger = logging.getLogger(__name__)

_ESPERA_ARRANQUE_SEGUNDOS = 10.0
_GRACIA_CIERRE_SEGUNDOS = 1.0
"""Cuánto se deja cerrar sola a una conexión ociosa al parar antes de abortarla."""
ESPERA_DRENAJE_SEGUNDOS = 30.0
"""Cuánto espera ``stop()`` a los turnos en vuelo antes de cancelarlos."""


def _es_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class GatewayChannel(IChannel):
    name = "gateway"

    def __init__(
        self,
        config: GatewayListenerConfig,
        agentes: Mapping[str, AgenteAlcanzable],
        identity_gate: IIdentityGate,
        *,
        espera_drenaje: float = ESPERA_DRENAJE_SEGUNDOS,
    ) -> None:
        self._cfg = config
        self._espera_drenaje = espera_drenaje
        self._store = SqliteDispositivos(config.db_filename)
        self._sesiones = SqliteSesiones(config.db_filename)
        self.hub = HubEventos(self._sesiones, retencion_horas=config.event_retention_hours)
        """Hub SSE del canal: el turno y la entrega proactiva publican por acá."""
        servicio = ServicioSesiones(self._sesiones, self.hub)
        self.instrucciones = InstruccionesDeSesion(self._sesiones)
        """Instrucciones por sesión: el wiring la registra en el ``run_agent`` de cada agente."""
        self._ficheros = SqliteFicheros(config.db_filename)
        almacen = AlmacenFicheros(self._ficheros)
        self.turnos = GestorTurnos(
            sesiones=self._sesiones, hub=self.hub, agentes=agentes, ficheros=self._ficheros
        )
        """Los turnos persistentes en curso: ``stop()`` los drena."""
        self.efimeros = GestorEfimeros(
            agentes=agentes,
            almacen=AlmacenEfimero(),
            sse_heartbeat_seconds=config.sse_heartbeat_seconds,
        )
        """Los turnos efímeros en curso y sus adjuntos temporales: ``stop()`` los cancela."""
        self.entrega = EntregaProactiva(
            sesiones=self._sesiones,
            servicio=servicio,
            hub=self.hub,
            store=self._store,
            identity_gate=identity_gate,
            agentes=agentes,
            almacen=almacen,
        )
        """Destinos proactivos: la usa el outbound de cada agente (enlace tardío)."""
        self.dispositivos = CentralDeDispositivos(self.hub)
        """Tools de dispositivo: las usan las tools proxy de cada agente (enlace tardío)."""
        self._app = create_app(
            store=self._store,
            identity_gate=identity_gate,
            agentes=agentes,
            rate_limit_per_minute=config.rate_limit_per_minute,
            sesiones=self._sesiones,
            hub=self.hub,
            servicio=servicio,
            turnos=self.turnos,
            efimeros=self.efimeros,
            dispositivos=self.dispositivos,
            sse_heartbeat_seconds=config.sse_heartbeat_seconds,
            almacen=almacen,
            max_upload_mb=config.max_upload_mb,
            confiar_cf_connecting_ip=_es_loopback(config.host),
        )
        self._purga: asyncio.Task[None] | None = None
        self._barrido: asyncio.Task[None] | None = None
        self._server: uvicorn.Server | None = None
        self._tarea: asyncio.Task[None] | None = None
        self._sock: socket.socket | None = None

    async def start(self) -> None:
        if self._tarea is not None:
            return
        cfg = self._cfg
        if not _es_loopback(cfg.host):
            logger.warning(
                "listeners.gateway.host=%s no es loopback: el listener queda expuesto. "
                "Se ignora CF-Connecting-IP (solo es confiable detrás de cloudflared en "
                "localhost) y el rate limit usa la IP del socket.",
                cfg.host,
            )
        await self._store.ensure_schema()
        await self._sesiones.ensure_schema()
        await self._ficheros.ensure_schema()
        self.hub.reabrir()
        self.turnos.reabrir()
        self.efimeros.reabrir()
        # El bind se hace ACÁ y no dentro de la tarea de uvicorn: un puerto ocupado tiene
        # que romper start() (``broadcast-arranque-observable``), no morir en una task de
        # fondo mientras se loguea éxito.
        # El certificado antes del bind: si no se puede crear, no queda un socket tomado.
        cert, clave = asegurar_certificado(Path(cfg.tls_dir))
        self._sock = self._bind(cfg.host, cfg.port)
        server = uvicorn.Server(
            uvicorn.Config(
                self._app,
                log_level="info",
                access_log=False,
                lifespan="off",
                ssl_certfile=str(cert),
                ssl_keyfile=str(clave),
                # Expuesto, ninguna cabecera de proxy (``X-Forwarded-For``) puede cambiar la
                # IP del socket en la que se apoya el rate limit.
                proxy_headers=_es_loopback(cfg.host),
            )
        )
        # Los signals los maneja el daemon (``should_exit``), igual que el admin server.
        server.capture_signals = _sin_signals  # type: ignore[method-assign,assignment]
        self._server = server
        self._tarea = asyncio.create_task(server.serve(sockets=[self._sock]), name="gateway-http")
        try:
            await self._esperar_arranque(server, self._tarea)
        except BaseException:
            await self.stop()
            raise
        # Purga de eventos vencidos: al arrancar y luego cada hora (tarea de fondo).
        self._purga = asyncio.create_task(self.hub.bucle_purga(), name="gateway-purga")
        # Barrido de adjuntos efímeros vencidos: al arrancar y luego cada hora.
        self._barrido = asyncio.create_task(
            self.efimeros.almacen.bucle_barrido(
                self.efimeros.workspaces(), self._cfg.ephemeral_attachment_ttl_hours
            ),
            name="gateway-barrido-efimeras",
        )
        logger.info(
            "Canal gateway escuchando (TLS) en %s:%d", cfg.host, self._sock.getsockname()[1]
        )

    @staticmethod
    def _bind(host: str, port: int) -> socket.socket:
        familia = socket.AF_INET6 if ":" in host else socket.AF_INET
        sock = socket.socket(familia, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((host, port))
        except OSError as exc:
            sock.close()
            raise OSError(
                f"Canal gateway: no se pudo escuchar en {host}:{port} "
                f"(listeners.gateway.host/port): {exc.strerror or type(exc).__name__}"
            ) from exc
        sock.set_inheritable(True)
        return sock

    @staticmethod
    async def _esperar_arranque(server: uvicorn.Server, tarea: asyncio.Task[None]) -> None:
        limite = asyncio.get_running_loop().time() + _ESPERA_ARRANQUE_SEGUNDOS
        while not server.started:
            if tarea.done():
                tarea.result()  # propaga la causa real
                raise RuntimeError("Canal gateway: el servidor HTTP terminó sin arrancar.")
            if asyncio.get_running_loop().time() > limite:
                raise TimeoutError("Canal gateway: el servidor HTTP no arrancó a tiempo.")
            await asyncio.sleep(0.02)

    async def stop(self) -> None:
        server, tarea, sock, purga = self._server, self._tarea, self._sock, self._purga
        barrido = self._barrido
        self._server = self._tarea = self._sock = self._purga = self._barrido = None
        for fondo in (purga, barrido):
            if fondo is not None:
                fondo.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await fondo
        # Drenaje: ya no entran turnos nuevos y los vivos terminan (o se cancelan) con los
        # SSE todavía abiertos, para que la app reciba la respuesta que se le debe.
        # A la vez: el peor caso es UNA espera de drenaje, no la suma de las dos.
        await asyncio.gather(
            self.turnos.drenar(self._espera_drenaje),
            self.efimeros.drenar(self._espera_drenaje),
        )
        # ``server.restarting`` y cierre de los SSE ANTES de pedirle a uvicorn que salga:
        # una conexión larga abierta le impediría terminar (``IChannel.stop`` drena).
        await self.hub.cerrar()
        if server is not None:
            server.should_exit = True
        if tarea is not None:
            if server is not None:
                await self._abortar_conexiones_ociosas(server, tarea)
            try:
                await tarea
            except Exception:  # noqa: BLE001 — un fallo al parar no debe tumbar el apagado
                logger.exception("Canal gateway: error al detener el servidor HTTP")
        if sock is not None:
            sock.close()

    @staticmethod
    async def _abortar_conexiones_ociosas(
        server: uvicorn.Server, tarea: asyncio.Task[None]
    ) -> None:
        """Tras una gracia corta, corta las conexiones OCIOSAS que siguen abiertas.

        Con TLS, cerrar una conexión keep-alive ociosa espera el ``close_notify`` del
        cliente (hasta 30 s en asyncio) y uvicorn espera a que se cierren todas. Solo se
        aborta una conexión sin respuesta en curso: una descarga o subida que sigue
        termina (y al terminar queda ociosa y se aborta en la vuelta siguiente).
        """
        await asyncio.wait({tarea}, timeout=_GRACIA_CIERRE_SEGUNDOS)
        while not tarea.done():
            for conexion in list(server.server_state.connections):
                ciclo = getattr(conexion, "cycle", None)
                if ciclo is not None and not ciclo.response_complete:
                    continue
                transporte = getattr(conexion, "transport", None)
                if transporte is not None:
                    transporte.abort()
            await asyncio.wait({tarea}, timeout=0.25)


class _sin_signals:  # noqa: N801 — sustituto de ``capture_signals`` (context manager no-op)
    def __enter__(self) -> None:
        return None

    def __exit__(self, *_: object) -> None:
        return None
