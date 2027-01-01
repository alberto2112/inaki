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

from inaki.channels.gateway.commands import Reloader
from inaki.channels.gateway.app import create_app
from inaki.channels.gateway.ephemeral_attachments import EphemeralStore
from inaki.channels.gateway.config import GatewayListenerConfig
from inaki.channels.gateway.devices import DeviceHub
from inaki.channels.gateway.ephemerals import EphemeralManager
from inaki.channels.gateway.delivery import ProactiveDelivery
from inaki.channels.gateway.files import FileStore, SqliteFiles
from inaki.channels.gateway.origin_backfill import backfill_origin
from inaki.channels.gateway.hub import EventHub
from inaki.channels.gateway.ports import ReachableAgent
from inaki.channels.gateway.instructions import SessionInstructions
from inaki.channels.gateway.service import SessionService
from inaki.channels.gateway.sessions import SqliteSessions
from inaki.channels.gateway.store import SqliteDevices
from inaki.channels.gateway.tls import ensure_certificate
from inaki.channels.gateway.turn_devices import SqliteChatDevices, TurnDevices
from inaki.channels.gateway.turns import TurnManager
from inaki.kernel.ports.agent_avatar_port import IAgentAvatars
from inaki.kernel.ports.channel_port import ChannelState, ChannelStatus, IChannel
from inaki.kernel.ports.identity_port import IIdentityGate

logger = logging.getLogger(__name__)

_STARTUP_WAIT_SECONDS = 10.0
_SHUTDOWN_GRACE_SECONDS = 1.0
"""Cuánto se deja cerrar sola a una conexión ociosa al parar antes de abortarla."""
DRAIN_WAIT_SECONDS = 30.0
"""Cuánto espera ``stop()`` a los turnos en vuelo antes de cancelarlos."""


def _is_loopback(host: str) -> bool:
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
        agents: Mapping[str, ReachableAgent],
        identity_gate: IIdentityGate,
        *,
        reloader: Reloader | None = None,
        avatars: IAgentAvatars | None = None,
        drain_wait: float = DRAIN_WAIT_SECONDS,
    ) -> None:
        self._cfg = config
        self._agents = agents
        self._drain_wait = drain_wait
        self._store = SqliteDevices(config.db_filename)
        self._sessions = SqliteSessions(config.db_filename)
        self.hub = EventHub(self._sessions, retention_hours=config.event_retention_hours)
        """Hub SSE del canal: el turno y la entrega proactiva publican por acá."""
        service = SessionService(self._sessions, self.hub)
        self._instructions = SessionInstructions(
            self._sessions, {agent_id: a.history_store for agent_id, a in agents.items()}
        )
        self._files = SqliteFiles(config.db_filename)
        file_store = FileStore(self._files)
        self.turns = TurnManager(
            sessions=self._sessions, hub=self.hub, agents=agents, files=self._files
        )
        """Los turnos persistentes en curso: ``stop()`` los drena."""
        self.ephemerals = EphemeralManager(
            agents=agents,
            file_store=EphemeralStore(),
            sse_heartbeat_seconds=config.sse_heartbeat_seconds,
        )
        """Los turnos efímeros en curso y sus adjuntos temporales: ``stop()`` los cancela."""
        self.delivery = ProactiveDelivery(
            sessions=self._sessions,
            service=service,
            hub=self.hub,
            store=self._store,
            identity_gate=identity_gate,
            agents=agents,
            file_store=file_store,
        )
        """Destinos proactivos: la usa el outbound de cada agente (enlace tardío)."""
        self.devices = DeviceHub(self.hub, store=self._store)
        """Lo que declaró cada dispositivo y sus llamadas: lo usan las tools de cada agente
        (enlace tardío)."""
        chat_devices = SqliteChatDevices(self._sessions)
        self.turn_devices = TurnDevices(chat_devices, self.hub)
        """Qué dispositivos usa cada turno (enlace tardío, ídem)."""
        self._app = create_app(
            store=self._store,
            identity_gate=identity_gate,
            agents=agents,
            rate_limit_per_minute=config.rate_limit_per_minute,
            sessions=self._sessions,
            hub=self.hub,
            service=service,
            instructions=self._instructions,
            turns=self.turns,
            ephemerals=self.ephemerals,
            devices=self.devices,
            chat_devices=chat_devices,
            sse_heartbeat_seconds=config.sse_heartbeat_seconds,
            file_store=file_store,
            max_upload_mb=config.max_upload_mb,
            trust_cf_connecting_ip=_is_loopback(config.host),
            reloader=reloader,
            avatars=avatars,
        )
        self._purge: asyncio.Task[None] | None = None
        self._sweep: asyncio.Task[None] | None = None
        self._server: uvicorn.Server | None = None
        self._task: asyncio.Task[None] | None = None
        self._sock: socket.socket | None = None
        self._failure: str | None = None
        """Tipo del error que impidió arrancar, para ``status()``."""

    async def start(self) -> None:
        if self._task is not None:
            return
        try:
            await self._listen()
        except Exception as exc:
            self._failure = type(exc).__name__
            raise
        self._failure = None

    async def status(self) -> ChannelStatus:
        state, detail = self._probe()
        return ChannelStatus(self.name, tuple(sorted(self._agents)), state, detail)

    def _probe(self) -> tuple[ChannelState, str | None]:
        if self._failure is not None:
            return ChannelState.ERROR, f"no arrancó ({self._failure})"
        if self._task is None or self._sock is None:
            return ChannelState.STOPPED, None
        if self._task.done():
            return ChannelState.ERROR, "el servidor HTTP terminó"
        return ChannelState.OK, f"{self._cfg.host}:{self._cfg.port}"

    async def _listen(self) -> None:
        cfg = self._cfg
        if not _is_loopback(cfg.host):
            logger.warning(
                "listeners.gateway.host=%s no es loopback: el listener queda expuesto. "
                "Se ignora CF-Connecting-IP (solo es confiable detrás de cloudflared en "
                "localhost) y el rate limit usa la IP del socket.",
                cfg.host,
            )
        await self._store.ensure_schema()
        await self._sessions.ensure_schema()
        await self._files.ensure_schema()
        await backfill_origin(self._files, self._agents)
        await self._instructions.migrate()
        await self.devices.load()
        self.hub.reopen()
        self.turns.reopen()
        self.ephemerals.reopen()
        # El bind se hace ACÁ y no dentro de la tarea de uvicorn: un puerto ocupado tiene
        # que romper start() (``broadcast-arranque-observable``), no morir en una task de
        # fondo mientras se loguea éxito.
        # El certificado antes del bind: si no se puede crear, no queda un socket tomado.
        cert, key = ensure_certificate(Path(cfg.tls_dir))
        self._sock = self._bind(cfg.host, cfg.port)
        server = uvicorn.Server(
            uvicorn.Config(
                self._app,
                log_level="info",
                access_log=False,
                lifespan="off",
                ssl_certfile=str(cert),
                ssl_keyfile=str(key),
                # Expuesto, ninguna cabecera de proxy (``X-Forwarded-For``) puede cambiar la
                # IP del socket en la que se apoya el rate limit.
                proxy_headers=_is_loopback(cfg.host),
            )
        )
        # Los signals los maneja el daemon (``should_exit``), igual que el admin server.
        server.capture_signals = _without_signals  # type: ignore[method-assign,assignment]
        self._server = server
        self._task = asyncio.create_task(server.serve(sockets=[self._sock]), name="gateway-http")
        try:
            await self._wait_for_startup(server, self._task)
        except BaseException:
            await self.stop()
            raise
        # Purga de eventos vencidos: al arrancar y luego cada hora (tarea de fondo).
        self._purge = asyncio.create_task(self.hub.purge_loop(), name="gateway-purga")
        # Barrido de adjuntos efímeros vencidos: al arrancar y luego cada hora.
        self._sweep = asyncio.create_task(
            self.ephemerals.file_store.sweep_loop(
                self.ephemerals.workspaces(), self._cfg.ephemeral_attachment_ttl_hours
            ),
            name="gateway-barrido-efimeras",
        )
        logger.info(
            "Canal gateway escuchando (TLS) en %s:%d", cfg.host, self._sock.getsockname()[1]
        )

    @staticmethod
    def _bind(host: str, port: int) -> socket.socket:
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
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
    async def _wait_for_startup(server: uvicorn.Server, task: asyncio.Task[None]) -> None:
        limit = asyncio.get_running_loop().time() + _STARTUP_WAIT_SECONDS
        while not server.started:
            if task.done():
                task.result()  # propaga la causa real
                raise RuntimeError("Canal gateway: el servidor HTTP terminó sin arrancar.")
            if asyncio.get_running_loop().time() > limit:
                raise TimeoutError("Canal gateway: el servidor HTTP no arrancó a tiempo.")
            await asyncio.sleep(0.02)

    async def stop(self) -> None:
        server, task, sock, purge = self._server, self._task, self._sock, self._purge
        sweep = self._sweep
        self._server = self._task = self._sock = self._purge = self._sweep = None
        for background in (purge, sweep):
            if background is not None:
                background.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await background
        # Drenaje: ya no entran turnos nuevos y los vivos terminan (o se cancelan) con los
        # SSE todavía abiertos, para que la app reciba la respuesta que se le debe.
        # A la vez: el peor caso es UNA espera de drenaje, no la suma de las dos.
        await asyncio.gather(
            self.turns.drain(self._drain_wait),
            self.ephemerals.drain(self._drain_wait),
        )
        # ``server.restarting`` y cierre de los SSE ANTES de pedirle a uvicorn que salga:
        # una conexión larga abierta le impediría terminar (``IChannel.stop`` drena).
        await self.hub.close()
        if server is not None:
            server.should_exit = True
        if task is not None:
            if server is not None:
                await self._abort_idle_connections(server, task)
            try:
                await task
            except Exception:  # noqa: BLE001 — un fallo al parar no debe tumbar el apagado
                logger.exception("Canal gateway: error al detener el servidor HTTP")
        if sock is not None:
            sock.close()

    @staticmethod
    async def _abort_idle_connections(server: uvicorn.Server, task: asyncio.Task[None]) -> None:
        """Tras una gracia corta, corta las conexiones OCIOSAS que siguen abiertas.

        Con TLS, cerrar una conexión keep-alive ociosa espera el ``close_notify`` del
        cliente (hasta 30 s en asyncio) y uvicorn espera a que se cierren todas. Solo se
        aborta una conexión sin respuesta en curso: una descarga o subida que sigue
        termina (y al terminar queda ociosa y se aborta en la vuelta siguiente).
        """
        await asyncio.wait({task}, timeout=_SHUTDOWN_GRACE_SECONDS)
        while not task.done():
            for connection in list(server.server_state.connections):
                cycle = getattr(connection, "cycle", None)
                if cycle is not None and not cycle.response_complete:
                    continue
                transport = getattr(connection, "transport", None)
                if transport is not None:
                    transport.abort()
            await asyncio.wait({task}, timeout=0.25)


class _without_signals:  # noqa: N801 — sustituto de ``capture_signals`` (context manager no-op)
    def __enter__(self) -> None:
        return None

    def __exit__(self, *_: object) -> None:
        return None
