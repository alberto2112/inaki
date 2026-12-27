"""Los runtimes: lo que el composition root entrega, ya ensamblado, tipado e inmutable.

``AgentRuntime`` es un agente listo (tier per-agente); ``HarnessRuntime`` es el
proceso entero (tier harness-global) con sus agentes, canales y servicios.
Los construye ``inaki.app.assembly.assemble`` UNA vez, al final, cuando todo
existe: ningún consumidor vuelve a preguntar ``getattr(x, "y", None)`` para
saber si algo "ya se wireó". Un campo ``X | None`` significa que la capacidad
no está configurada para ese agente (sub-agente, canal apagado, fotos apagadas),
nunca que falta una pasada.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from typing import Any, Protocol
from dataclasses import dataclass

from inaki.agents.delegation.background_queue import BackgroundDelegationQueueAdapter
from inaki.agents.dispatcher import LLMDispatcherAdapter
from inaki.app.backup_service import BackupService
from inaki.app.reloader import DaemonReloader
from inaki.channels.telegram.bot import TelegramBot
from inaki.channels.telegram.broadcast.egress import BroadcastEgress
from inaki.channels.telegram.rate_limit import GroupRateLimit
from inaki.channels.telegram.broadcast.tcp import TcpBroadcastAdapter
from inaki.channels.telegram.files.ports import IFileDownloader, IFileRecordRepo
from inaki.config import AgentConfig, AgentRegistry, GlobalConfig
from inaki.kernel.domain.channel_outbound_registry import ChannelOutboundRegistry
from inaki.kernel.domain.channel_router import ChannelRouter
from inaki.kernel.ports.agent_avatar_port import IAgentAvatars
from inaki.kernel.ports.channel_port import IChannel
from inaki.kernel.ports.embedding_port import IEmbeddingProvider
from inaki.kernel.ports.llm_port import ILLMProvider
from inaki.kernel.ports.memory_port import IMemoryRepository
from inaki.kernel.ports.scope_registry_port import IScopeRegistry
from inaki.kernel.ports.tool_config_port import IToolConfigStore
from inaki.kernel.ports.turn_tracer_port import ITurnTracer
from inaki.kernel.conversation_history import ConversationHistory
from inaki.kernel.run_agent import RunAgentUseCase
from inaki.kernel.run_agent_one_shot import RunAgentOneShotUseCase
from inaki.identity.use_cases.relabel import RelabelLinkUseCase
from inaki.identity.wiring import Identity
from inaki.knowledge.wiring import KnowledgeBundle
from inaki.memory.adapters.sqlite_history_store import SQLiteHistoryStore
from inaki.memory.use_cases.consolidate_all_agents import ConsolidateAllAgentsUseCase
from inaki.memory.use_cases.consolidate_memory import ConsolidateMemoryUseCase
from inaki.memory.use_cases.reconcile_memory import ReconcileMemoryUseCase
from inaki.memory.use_cases.regenerate_digests import RegenerateMissingDigests
from inaki.perception.use_cases.process_photo import ProcessPhotoUseCase
from inaki.perception.use_cases.transcribe_audio import TranscribeAudioUseCase
from inaki.scheduler.ports.use_case import IManualTaskRunner
from inaki.scheduler.use_cases.schedule_task import ScheduleTaskUseCase
from inaki.scheduler.wiring import SchedulerBundle, reconcile_builtins
from inaki.shared.errors import AgentNotFoundError
from inaki.skills.yaml_skill_repo import YamlSkillRepository
from inaki.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AgentRuntime:
    """Un agente ensamblado. Los nombres son los que ya consumen el bot, REST y el
    scheduler (``BotSources``, ``AdminAgentRuntime``, ``LLMDispatcherAdapter``)."""

    # Identidad y kernel
    agent_config: AgentConfig
    run_agent: RunAgentUseCase
    run_agent_one_shot: RunAgentOneShotUseCase
    scope_registry: IScopeRegistry
    tracer: ITurnTracer

    # Módulos (pasada 1: se construyen con la config del agente)
    llm: ILLMProvider
    embedder: IEmbeddingProvider
    memory: IMemoryRepository
    history_store: SQLiteHistoryStore
    history: ConversationHistory
    skills: YamlSkillRepository
    tools: ToolRegistry
    knowledge: KnowledgeBundle
    consolidate_memory: ConsolidateMemoryUseCase | None
    reconcile_memory: ReconcileMemoryUseCase | None
    transcribe_audio: TranscribeAudioUseCase | None
    channel_outbound_registry: ChannelOutboundRegistry

    # Wired por el harness (pasada 3). ``None`` por CONFIG, no por orden.
    schedule_task: ScheduleTaskUseCase | None
    manual_task_runner: IManualTaskRunner | None
    process_photo: ProcessPhotoUseCase | None
    broadcast_egress: BroadcastEgress | None
    broadcast_adapter: TcpBroadcastAdapter | None
    group_rate_limit: GroupRateLimit | None
    telegram_file_repo: IFileRecordRepo | None
    telegram_file_downloader: IFileDownloader | None


class _UserLookup(Protocol):
    async def get_user(self, user_id: str) -> object | None: ...


async def warn_unknown_cli_users(agents: Iterable[Any], store: _UserLookup) -> None:
    """ERROR por cada agente cuyo ``channels.cli.user`` no es un usuario registrado.

    El CLI habla con la identidad ``("user", slug)``: con un slug que nadie más usa, lo
    dicho por el CLI no se une a lo que el agente sabe de esa persona por los demás
    canales. No aborta el arranque (el CLI sigue funcionando), pero el log nombra lo
    que se pierde y cómo arreglarlo."""
    for agent in agents:
        slug = getattr(agent.channels.get("cli"), "user", None)
        if not slug:
            continue
        try:
            user = await store.get_user(slug)
        except Exception:
            logger.exception(
                "Agente '%s': no se pudo comprobar channels.cli.user=%r contra identity.db.",
                agent.id,
                slug,
            )
            continue
        if user is None:
            logger.error(
                "Agente '%s': channels.cli.user=%r no es un usuario registrado. Lo que se "
                "hable por el CLI no se une a lo que el agente sabe de esa persona por otros "
                "canales. Usá el slug de un usuario existente o crealo con `inaki users add`.",
                agent.id,
                slug,
            )


@dataclass(frozen=True)
class HarnessRuntime:
    """El proceso: tier harness-global + los agentes + los canales."""

    global_config: GlobalConfig
    registry: AgentRegistry
    agents: Mapping[str, AgentRuntime]
    channels: tuple[IChannel, ...]
    scheduler: SchedulerBundle
    background_queue: BackgroundDelegationQueueAdapter
    consolidate_all: ConsolidateAllAgentsUseCase
    router: ChannelRouter
    dispatcher: LLMDispatcherAdapter
    reloader: DaemonReloader
    tool_config_store: IToolConfigStore
    scope_registry: IScopeRegistry
    tracer: ITurnTracer
    telegram_bots: Mapping[str, TelegramBot]
    # Identidad de usuario (harness-global). ``identity.identify`` es la compuerta
    # (``IIdentityGate``) que la pasada de canales entregará a cada bot.
    identity: Identity
    relabel_link: RelabelLinkUseCase
    # Avatar de los agentes principales (``<carpeta del agente>/avatar.webp``); lo consume el gateway.
    avatars: IAgentAvatars
    # Las copias de seguridad del daemon (tool ``backup`` y endpoints de descarga). ``None``
    # fuera del daemon: sin las exportaciones de proceso de ``run_daemon_mode``.
    backup: BackupService | None = None
    # Un regenerador de digests por agente regular: recrea al arrancar los de la ruta por agente.
    digest_regenerators: tuple[RegenerateMissingDigests, ...] = ()

    def get_agent(self, agent_id: str) -> AgentRuntime:
        if agent_id not in self.agents:
            raise AgentNotFoundError(
                f"Agente '{agent_id}' no encontrado o falló al inicializar. "
                f"Disponibles: {list(self.agents)}"
            )
        return self.agents[agent_id]

    async def startup(self) -> None:
        """Arranca el scheduler (tras sembrar sus builtins) y la cola de background.
        Los canales (bots, broadcast) los arranca el runner vía ``channels``."""
        await self._start_identity()
        await warn_unknown_cli_users(self.registry.list_regular(), self.identity.store)
        await self._regenerate_digests()
        if self.global_config.scheduler.enabled:
            await self._reconcile_builtins()
            await self.scheduler.service.start()
            logger.info("SchedulerService iniciado")
        await self.background_queue.start()
        logger.info("BackgroundDelegationQueue iniciada")

    async def _regenerate_digests(self) -> None:
        """Recrea los digests que faltan en la carpeta de entidad de cada agente.

        Cada regenerador loguea ERROR si falla y no propaga: el arranque no se aborta."""
        for regenerator in self.digest_regenerators:
            await regenerator.execute()

    async def _start_identity(self) -> None:
        """Reintenta los reetiquetados pendientes y avisa si nadie podría operar.

        Ninguno de los dos aborta el arranque: sin esto el daemon seguiría sirviendo, pero
        el log dice qué capacidad quedó coja.
        """
        try:
            completed = await self.relabel_link.retry_pending()
            if completed:
                logger.info(
                    "Reetiquetado de identidad: %d vínculo(s) pendiente(s) completado(s)",
                    completed,
                )
        except Exception:
            logger.exception(
                "El reetiquetado de los vínculos de identidad pendientes QUEDÓ SIN REINTENTAR: "
                "esas conversaciones siguen bajo su identidad de canal hasta el próximo arranque."
            )
        try:
            operators = await self.identity.manage.count_operators()
        except Exception:
            logger.exception(
                "No se pudo leer identity.db: el conteo de operadores y la identidad de "
                "usuario pueden no estar disponibles."
            )
            return
        if operators == 0:
            logger.warning(
                "No hay ningún usuario operador activo: nadie podrá usar los comandos de "
                "operador ni la tool `users` de privilegio. Creá uno con "
                "`inaki users add <id> --operator`."
            )

    async def shutdown(self) -> None:
        await self.background_queue.stop()
        logger.info("BackgroundDelegationQueue detenida")
        await self.scheduler.service.stop()
        logger.info("SchedulerService detenido")

    async def _reconcile_builtins(self) -> None:
        """QUÉ reconciliar lo decide el harness; CÓMO, el módulo scheduler."""
        photos_cfg = getattr(self.global_config, "photos", None)
        face_dedup: tuple[str, str] | None = None
        if photos_cfg is not None and photos_cfg.enabled and photos_cfg.dedup.enabled:
            agent_id = next(
                (aid for aid, a in self.agents.items() if a.process_photo is not None), None
            )
            if agent_id is None:
                logger.warning("face_dedup_nightly: no hay agentes con photos wired — omitido")
            else:
                face_dedup = (photos_cfg.dedup.schedule, agent_id)
        await reconcile_builtins(
            self.scheduler,
            consolidation_schedule=self.global_config.memories.consolidation.schedule,
            reconciliations=[
                (cfg.id, cfg.memories.reconciliation.schedule)
                for cfg in self.registry.list_all()
                if not self.registry.is_sub_agent(cfg.id) and cfg.memories.reconciliation.enabled
            ],
            face_dedup=face_dedup,
        )
