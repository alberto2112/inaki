"""
Daemon runner — arranca todos los canales de todos los agentes en un único event loop.

Se ejecuta como servicio systemd. Levanta en paralelo:
  - Un admin server FastAPI/uvicorn (puerto global único — toda la superficie
    REST vive acá, ruteada por agent_id)
  - Los canales del container (``IChannel``: hoy un ``TelegramChannel`` por agente
    con canal telegram), sin saber cuál es cuál

Maneja SIGTERM/SIGINT para shutdown gracioso (systemd KillMode=process).
También soporta reload in-place: cuando alguien señaliza ``app_container.reloader``
(vía ``inaki reload``, ``POST /admin/reload`` o ``/reload`` en Telegram), el runner
cierra todos los canales, ejecuta ``app_container.shutdown()``, olvida los módulos de
las extensiones (para que el re-bootstrap importe su código FRESCO del disco),
re-bootstrappea config y vuelve a levantar todo.
"""

from __future__ import annotations

import asyncio
import logging
import signal
from contextlib import nullcontext
from collections.abc import Awaitable
from typing import TYPE_CHECKING, Callable

from inaki.extensions import forget_extension_modules
from inaki.observability import startup_event

if TYPE_CHECKING:
    from inaki.config import AgentRegistry
    from inaki.app.runtime import HarnessRuntime

logger = logging.getLogger(__name__)


# Tipo del factory que produce un (HarnessRuntime, AgentRegistry) en cada iteración
# del loop de reload. Se invoca al primer arranque y otra vez por cada reload.
BootstrapFn = Callable[[], tuple["HarnessRuntime", "AgentRegistry"]]

# Hook que corre en CADA iteración, justo después de arrancar los canales (cuando los
# bots ya están inicializados). Recibe el runtime de esa iteración.
OnStartupFn = Callable[["HarnessRuntime"], Awaitable[None]]


#: Segundos que uvicorn espera a las peticiones en curso en el APAGADO del proceso. En un
#: reload no hay tope: un turno de ``inaki chat`` que pidió el reload (``config set``) tiene
#: que poder terminar su última llamada al LLM. Al apagar, sin tope, una descarga de backup
#: hacia un cliente lento retiene el proceso hasta que systemd lo mata (``TimeoutStopSec=30``).
_GRACEFUL_SHUTDOWN_SECONDS = 5


async def _run_admin_server(app_container, admin_cfg, servers: list) -> None:
    """Arranca el admin server global del daemon."""
    import uvicorn

    from inaki.channels.rest.app import create_admin_app
    from inaki.config.wiring import build_config_web

    if admin_cfg.auth_key is None:
        logger.warning(
            "Admin auth_key no configurada — endpoints protegidos devolverán 403. "
            "Configurala en global.yaml: admin.auth_key"
        )

    app = create_admin_app(
        app_container,
        admin_auth_key=admin_cfg.auth_key,
        config_web=build_config_web(daemon=True),
        backup=app_container.backup,
    )
    config = uvicorn.Config(
        app,
        host=admin_cfg.host,
        port=admin_cfg.port,
        log_level="info",
        access_log=True,
    )
    server = uvicorn.Server(config)
    # Desactivamos la captura de signals de uvicorn: los maneja el daemon
    # vía should_exit para un shutdown coordinado de todos los canales.
    # En uvicorn >= 0.34 el hook viejo `install_signal_handlers` fue reemplazado
    # por el context manager `capture_signals`, que `serve()` siempre invoca
    # como `with self.capture_signals(): await self._serve(...)`. Sustituirlo
    # por `nullcontext` lo neutraliza sin tocar el flow de `serve()`.
    server.capture_signals = nullcontext  # type: ignore[method-assign,assignment]
    servers.append(server)
    logger.info("Admin server iniciado en %s:%d", admin_cfg.host, admin_cfg.port)
    await server.serve()


def _build_channel_tasks(app_container, registry) -> tuple[list[asyncio.Task], list]:
    """Construye las tasks de larga duración de una iteración del runner (hoy: el admin server).

    Se llama una vez por arranque y otra vez por cada reload. Los canales de
    mensajería NO son tasks: son ``IChannel`` con ``start()``/``stop()`` (ver
    ``_start_channels``).
    """
    tasks: list[asyncio.Task] = []
    uvicorn_servers: list = []

    # Admin server — global, puerto único. Toda la superficie REST (chat, tools,
    # send, gestión) vive acá, ruteada por agent_id.
    admin_cfg = app_container.global_config.admin
    admin_task = asyncio.create_task(
        _run_admin_server(app_container, admin_cfg, uvicorn_servers),
        name="admin",
    )
    tasks.append(admin_task)
    return tasks, uvicorn_servers


async def _start_channels(app_container) -> list:
    """Arranca cada ``IChannel`` del container; uno que falle no tumba a los demás.

    Devuelve los que arrancaron (son los que hay que detener después). El fallo
    queda como ``startup.resource`` con ``status=error`` — el daemon sigue con lo
    que sí levantó, y el operador tiene la línea que lo explica.
    """
    started: list = []
    for channel in app_container.channels:
        try:
            await channel.start()
            started.append(channel)
        except Exception as exc:  # noqa: BLE001 — un canal roto no apaga el daemon
            startup_event(logger, f"channel:{channel.name}", status="error", reason=str(exc))
            logger.exception("El canal '%s' no arrancó", channel.name)
    return started


async def _stop_channels(channels: list) -> None:
    for channel in reversed(channels):
        try:
            await channel.stop()
        except Exception:  # noqa: BLE001
            logger.exception("Error deteniendo el canal '%s'", channel.name)


async def _shutdown_iteration(
    tasks: list[asyncio.Task],
    pending: set[asyncio.Task],
    done: set[asyncio.Task],
    uvicorn_servers: list,
    app_container,
    channels: list | None = None,
    *,
    final: bool = False,
) -> None:
    """Cierra una iteración del runner: canales, uvicorn graceful, tasks, app_container.shutdown.

    ``final`` es el apagado del proceso (no un reload): solo entonces uvicorn corta las
    peticiones que sigan en curso tras ``_GRACEFUL_SHUTDOWN_SECONDS``."""
    # Primero los canales: dejan de recibir mensajes antes de que caiga lo que
    # los atiende (scheduler, cola de background).
    await _stop_channels(channels or [])

    # Shutdown gracioso de uvicorn: should_exit = True deja que uvicorn
    # haga su propio teardown del lifespan en lugar de recibir un
    # CancelledError en mitad de starlette.routing.lifespan.
    for server in uvicorn_servers:
        if final:
            # uvicorn lee el tope al parar, no al construirse: fijarlo acá lo deja solo
            # para el apagado.
            server.config.timeout_graceful_shutdown = _GRACEFUL_SHUTDOWN_SECONDS
        server.should_exit = True

    # Cancelar las tasks restantes (el admin termina solo cuando should_exit
    # toma efecto, pero igual lo esperamos en el gather).
    for task in pending:
        if task.get_name() != "admin":
            task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)

    # Reportar si alguna tarea falló antes del shutdown (excluye señales internas)
    _internal_names = {"shutdown", "reload"}
    for task in done:
        if task.get_name() not in _internal_names and not task.cancelled():
            exc = task.exception()
            if exc:
                logger.error("Tarea '%s' falló con: %s", task.get_name(), exc)

    # Scheduler shutdown
    await app_container.shutdown()


async def run_daemon(
    bootstrap_fn: BootstrapFn,
    initial: tuple["HarnessRuntime", "AgentRegistry"] | None = None,
    on_startup: OnStartupFn | None = None,
) -> None:
    """
    Arranca todos los canales de todos los agentes en paralelo. Loop de reload-aware:
    cuando ``app_container.reloader`` se dispara, cierra todo, re-bootstrappea config y
    vuelve a levantar el ciclo. Termina ante SIGTERM/SIGINT, o con ``SystemExit(1)`` si
    un re-bootstrap falla (exit != 0 para que systemd reinicie; nunca muere con exit 0).

    Args:
        bootstrap_fn: factory que produce ``(HarnessRuntime, AgentRegistry)``. Se invoca en
            cada reload (NO en la primera iter si ``initial`` está presente).
        initial: tupla pre-construida ``(HarnessRuntime, AgentRegistry)`` para usar en la
            primera iter. Permite que el caller valide config antes de entrar al runner
            sin pagar el costo del bootstrap dos veces.
        al_arrancar: hook opcional que corre tras ``_start_channels`` en cada iteración
            (hoy: entregar los avisos que ``config set`` dejó pendientes). NUNCA corta el
            arranque: si levanta, se loguea con traceback y el daemon sigue.
    """
    shutdown_event = asyncio.Event()

    def _handle_signal(*_):
        logger.info("Señal de apagado recibida — iniciando shutdown gracioso")
        shutdown_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, _handle_signal)

    iteration = 0
    while True:
        iteration += 1
        if iteration == 1 and initial is not None:
            app_container, registry = initial
        else:
            if iteration > 1:
                logger.info("Daemon recargando — re-bootstrap (iter %d)", iteration)
                # Una vez por ciclo, NO por agente: el assembly descubre las extensiones
                # una vez por agente y todos deben compartir los mismos módulos.
                forgotten = forget_extension_modules()
                logger.info("Reload: %d módulo(s) de extensiones se re-importan", forgotten)
            try:
                app_container, registry = bootstrap_fn()
            except Exception as exc:
                # Exit 1, NUNCA un ``return``: el ``return`` terminaba el proceso con
                # exit 0 y la unidad (``Restart=on-failure``) no lo reiniciaba — el
                # daemon quedaba muerto en silencio después de un ``/reload``. Los
                # errores del operador no llegan acá: ``config_boundary`` ya salió con
                # su mensaje limpio. Lo que llega es un bug, y su traceback ES la pista.
                startup_event(logger, "reload", status="error", reason=str(exc))
                logger.exception(
                    "Bootstrap falló en iter %d — saliendo con exit 1 para que systemd "
                    "reinicie desde disco",
                    iteration,
                )
                raise SystemExit(1) from exc

        await app_container.startup()
        channels = await _start_channels(app_container)
        if on_startup is not None:
            try:
                await on_startup(app_container)
            except Exception:  # noqa: BLE001 — un aviso fallido no tumba un daemon sano
                logger.exception("El hook al_arrancar falló — el daemon sigue")
        tasks, uvicorn_servers = _build_channel_tasks(app_container, registry)

        logger.info(
            "Daemon iniciado: %d tarea(s) activa(s): %s",
            len(tasks),
            [t.get_name() for t in tasks],
        )

        shutdown_task = asyncio.create_task(shutdown_event.wait(), name="shutdown")
        reload_task = asyncio.create_task(app_container.reloader.wait_for_reload(), name="reload")

        done, pending = await asyncio.wait(
            [*tasks, shutdown_task, reload_task],
            return_when=asyncio.FIRST_COMPLETED,
        )

        await _shutdown_iteration(
            tasks,
            pending,
            done,
            uvicorn_servers,
            app_container,
            channels,
            final=shutdown_event.is_set() or not app_container.reloader.was_triggered(),
        )

        if app_container.reloader.was_triggered() and not shutdown_event.is_set():
            logger.info("Reload solicitado — recargando config y canales")
            continue

        break

    logger.info("Daemon apagado limpiamente.")
