"""Bootstrap del composition root: config → logging → registry → container → daemon.

Es el ÚNICO lugar donde se encadenan la carga de config (con su borde de errores),
el logging del proceso y el ensamblado del ``HarnessRuntime``. ``inaki daemon`` lo
invoca; cada reload lo vuelve a invocar desde cero.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING

from inaki.observability import is_debug_enabled, setup_logging

if TYPE_CHECKING:
    from inaki.app.runtime import HarnessRuntime
    from inaki.config.runtime_overrides import RuntimeOverrides


def bootstrap(
    config_dir: Path,
    agents_dir: Path,
    overrides: RuntimeOverrides | None = None,
    *,
    exit_code: int | None = None,
):
    """Carga config, logging y registry. Retorna (global_config, registry).

    ``overrides`` es la capa de overrides en memoria (``config set``): el loader la apila
    después de los YAML. ``None`` (o un store vacío) deja el comportamiento de siempre.

    ``exit_code`` es el exit de una config rechazada: ``EXIT_CONFIG`` (la unidad no
    reinicia) por defecto; el reload pasa ``EXIT_RESTART`` (ver ``inaki.config.boundary``).
    """
    from inaki.config import AgentRegistry, load_global_config
    from inaki.config.boundary import EXIT_CONFIG, config_boundary
    from inaki.config.tolerance import ConfigIssues

    # Lo que la carga ignora se junta acá y sale al log cuando ya hay logging.
    issues = ConfigIssues()
    code = EXIT_CONFIG if exit_code is None else exit_code
    with config_boundary(str(config_dir), exit_code=code):
        global_config, global_raw = load_global_config(
            config_dir,
            runtime=overrides.global_layer() if overrides else None,
            issues=issues,
        )

    # --debug gana sobre app.debug; con debug el nivel es DEBUG sin importar log_level.
    app_cfg = global_config.app
    level = "DEBUG" if is_debug_enabled(app_cfg.debug) else app_cfg.log_level
    setup_logging(level, app_cfg.log_format)

    # El registry va DENTRO del borde: los YAML de agente validan acá
    # (`_check_top_level`, shape legacy, unicidad de canal), y su `ConfigError`
    # salía crudo porque el `try` cubría la carga del global y nada más. El
    # mensaje del core era bueno; llegaba enterrado bajo el traceback.
    try:
        with config_boundary(str(agents_dir), exit_code=code):
            registry = AgentRegistry(
                agents_dir,
                global_raw,
                runtime_per_agent=overrides.layers_per_agent() if overrides else None,
                issues=issues,
            )
    finally:
        issues.log()  # también si aborta: son pistas del mismo problema
    if not registry.list_all():
        print(
            f"No hay agentes configurados en {agents_dir}. "
            "Crea la carpeta de un agente (agents/main/<id>/ con su SOUL.md) para comenzar.",
            file=sys.stderr,
        )
        # Es config del operador como cualquier otra: un reinicio no crea el agente.
        sys.exit(code)

    return global_config, registry


def post_startup_warnings(
    overrides: RuntimeOverrides,
) -> Callable[[HarnessRuntime], Awaitable[None]]:
    """Hook ``on_startup``: entrega al chat de origen los avisos que ``config set`` dejó.

    Corre tras ``_start_channels``, con el runtime NUEVO: manda por el outbound del
    agente (el mismo egress único que usa ``POST /admin/send``). Un fallo de envío —o un
    destino que ya no existe— es un WARNING que nombra el destino: el cambio ya está
    aplicado y el aviso es cortesía. Cada aviso se entrega una sola vez
    (``take_warnings`` vacía la lista).

    El aviso NO se persiste (``record_history=False``): es feedback del arnés al
    operador, no algo que dijo el agente. En ``history.db`` el LLM lo leería como
    una respuesta propia sobre un cambio de modelo que no recuerda haber hecho.
    """
    from inaki.kernel.domain.outbound_kind import OutboundKind

    log = logging.getLogger(__name__)

    async def hook(app_container: HarnessRuntime) -> None:
        for warning in overrides.take_warnings():
            target = f"{warning.channel}:{warning.chat_id} (agente '{warning.agent_id}')"
            try:
                outbound = app_container.get_agent(warning.agent_id).channel_outbound_registry.get(
                    warning.channel
                )
                await outbound.send(
                    chat_id=warning.chat_id,
                    kind=OutboundKind.TEXT,
                    text=warning.text,
                    record_history=False,
                )
            except Exception as exc:  # noqa: BLE001 — cortesía: nunca corta el arranque
                log.warning(
                    "No se pudo entregar el aviso de config (set) a %s: %s",
                    target,
                    exc,
                    exc_info=True,
                )

    return hook


def background_warnings() -> Callable[[HarnessRuntime], Awaitable[None]]:
    """Hook ``on_startup``: avisa a los padres de las delegaciones que el reinicio cortó.

    Corre tras ``_start_channels``, con el runtime NUEVO (REQ-BGD-11), nunca dentro de
    ``startup()``: el aviso sale por los canales y estos todavía no estaban arriba. Solo
    PROGRAMA el aviso y vuelve: dispara un turno completo del agente padre (llamada al LLM,
    10-60 s) y el runner espera este hook ANTES de levantar las tareas de los canales —
    esperarlo dejaría al bot sordo todo ese rato.
    """

    async def hook(app_container: HarnessRuntime) -> None:
        app_container.background_queue.schedule_post_startup_warnings()

    return hook


def compose_on_startup(
    *hooks: Callable[[HarnessRuntime], Awaitable[None]],
) -> Callable[[HarnessRuntime], Awaitable[None]]:
    """Un solo hook ``on_startup`` que corre varios, en orden, cada uno AISLADO.

    El runner acepta un único hook y si levanta lo loguea y sigue; con dos hooks a secas,
    uno roto dejaría sin correr al siguiente. Acá cada uno va en su propio ``try``: un
    aviso de config que falla no apaga el aviso de las delegaciones cortadas (ni al revés).
    """
    log = logging.getLogger(__name__)

    async def hook(app_container: HarnessRuntime) -> None:
        for h in hooks:
            try:
                await h(app_container)
            except Exception:  # noqa: BLE001 — un aviso fallido no tumba un daemon sano
                log.exception("Un hook al_arrancar falló (%s) — se sigue con el resto", h)

    return hook


def run_daemon_mode(config_dir: Path, agents_dir: Path, global_config, registry) -> None:
    """Arranca todos los canales en modo servicio systemd.

    Recibe paths + el bootstrap inicial ya hecho. El primer arranque usa el initial
    (sin re-leer config), y cada reload re-invoca ``_bootstrap`` desde cero leyendo
    el contenido actual de ``config_dir`` / ``agents_dir``.
    """
    import logging

    from inaki.app.runner import run_daemon
    from inaki.app.assembly import assemble
    from inaki.config.boundary import EXIT_RESTART, config_boundary
    from inaki.backup.wiring import build_backup_jobs
    from inaki.config.home import get_inaki_home
    from inaki.config.runtime_overrides import RuntimeOverrides

    logger = logging.getLogger(__name__)
    logger.info("Iniciando Inaki en modo daemon")

    # ``assemble`` también rechaza config (provider inexistente, credencial
    # faltante): lo que el loader no puede saber lo sabe la factory. Va dentro del
    # MISMO borde que la carga, en el arranque y en cada reload — si no, ese
    # ``ConfigError`` sale enterrado bajo el traceback.
    # El store de ``config set`` es estado del PROCESO: nace acá, UNA vez, y sobrevive al
    # loop de reload (que reconstruye todo lo demás). El arranque y cada re-bootstrap
    # reciben este mismo objeto; si el proceso muere, muere con él (nada va a disco).
    overrides = RuntimeOverrides()
    # Las exportaciones de backup, igual: estado del proceso, para que un ``/reload`` no
    # corte una en curso. ``start`` marca ``interrupted`` las que dejó vivas un proceso
    # anterior que murió (SIGKILL, OOM); ``shutdown`` cancela la viva al salir.
    backup_jobs = build_backup_jobs(get_inaki_home())
    swept = backup_jobs.start()
    if swept:
        logger.warning(
            "Backup: %d exportación(es) quedaron a medias al detenerse el proceso anterior "
            "(marcadas interrupted, sin ZIP)",
            len(swept),
        )

    with config_boundary(str(config_dir)):
        initial = assemble(
            global_config,
            registry,
            config_dir=config_dir,
            overrides=overrides,
            backup_jobs=backup_jobs,
        )

    # El reload sale con EXIT_REINICIAR, no EXIT_CONFIG: este proceso puede traer overrides
    # que el disco no tiene, y el reinicio leyendo disco puede arrancar sano. Si no, el
    # arranque limpio sale con EXIT_CONFIG y la unidad se para ahí (sin loop).
    def bootstrap_fn():
        gc, reg = bootstrap(config_dir, agents_dir, overrides=overrides, exit_code=EXIT_RESTART)
        with config_boundary(str(config_dir), exit_code=EXIT_RESTART):
            runtime = assemble(
                gc, reg, config_dir=config_dir, overrides=overrides, backup_jobs=backup_jobs
            )
            return runtime, reg

    try:
        asyncio.run(
            run_daemon(
                bootstrap_fn,
                initial=(initial, registry),
                on_startup=compose_on_startup(
                    post_startup_warnings(overrides), background_warnings()
                ),
            )
        )
    finally:
        # Dentro del ``TimeoutStopSec=30`` de la unidad: uvicorn ya cerró (5 s de gracia)
        # y el hilo de la exportación, si no para en 10 s, queda marcado ``interrupted``.
        backup_jobs.shutdown(timeout=10.0)
