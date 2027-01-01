"""El ensamblador: cinco pasadas explícitas que producen un ``HarnessRuntime``.

Es el composition root de verdad: el ÚNICO sitio que decide el ORDEN y reparte
lo que un módulo necesita de otro. No sabe cómo se arma nada (eso es del
``wiring.py`` de cada módulo); sabe cuándo y con qué.

Las pasadas, en el orden en que corren y con lo que cada una necesita de la
anterior como PARÁMETROS (no como atributos que "ya deberían estar"):

0. **Estado compartido** — store del Tool Config Protocol, scope registry,
   tracer, reloader, y los registros de enlace tardío (ver abajo).
1. **Por agente** — ``_build_agent``: llm, embedding, memoria, historial,
   skills, tools builtin, knowledge, extensiones, voz, ``run_agent``, one-shot y
   los jobs de memoria. Produce un ``_Draft``: una dataclass PRIVADA y mutable
   del ensamblador que nunca sale de este módulo.
2. **Harness** — router de canales, dispatcher, cola background, consolidate-all,
   scheduler, singletons de fotos, repo de ficheros de Telegram, identidad
   (``Identity``: un solo ``identity.db``, harness-global).
3. **Cruzar** — con todos los agentes construidos: delegación, tool del
   scheduler, fotos, tools de Telegram y broadcast, sub-agentes de memoria,
   identidad (tool ``users`` por agente y el reetiquetador de cada uno). Cada
   ``_wire_*`` registra tools sobre los objetos del borrador y anota en él lo que
   irá al runtime. Las mutaciones legítimas (registrar una tool,
   ``set_background_queue``, ``set_extractor``) actúan sobre los objetos; el
   runtime nunca las ve.
4. **Canales** — bot + ``TelegramChannel`` por agente con Telegram activo.
5. **Ensamblar** — ``AgentRuntime`` por agente y ``HarnessRuntime``: el único
   sitio que construye los runtimes, inmutables.

Enlace tardío: el router, el dispatcher y las tools de Telegram necesitan
resolver un agente o un bot EN RUNTIME, y en la pasada 2 los runtimes todavía
no existen. Reciben un dict vacío que la pasada 5 rellena (``_Registries``):
el objeto es el mismo, el contenido llega al final. Es la única mutación que
sobrevive al ensamblado, y está acotada a esos dos dicts.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any
from pathlib import Path

from inaki.agents.dispatcher import LLMDispatcherAdapter
from inaki.agents.scope_registry import InMemoryScopeRegistryAdapter
from inaki.agents.wiring import (
    build_agent_avatars,
    build_background_queue,
    build_background_task_store,
    build_background_tasks_tool,
    build_delegate_tool,
    build_discovery_section,
    build_ephemeral_child,
)
from inaki.app.backup_service import BackupService, ChannelFileSender
from inaki.app.extensions import register_extensions, verify_private_exts
from inaki.backup.jobs import BackupJobs
from inaki.backup.wiring import build_backup_tool
from inaki.extensions.loader import extensions_in
from inaki.app.instance_files import (
    BACKGROUND_TASKS_DB,
    FACES_DB,
    TELEGRAM_FILES_DB,
    data_db_path,
)
from inaki.app.reloader import DaemonReloader
from inaki.app.runtime import AgentRuntime, HarnessRuntime
from inaki.app.settings import build_one_shot_settings, build_run_agent_settings
from inaki.channels.telegram.bot import TelegramBot
from inaki.channels.telegram.config import active_telegram_config
from inaki.channels.telegram.files.ports import IFileDownloader, IFileRecordRepo
from inaki.channels.gateway.config import GatewayListenerConfig
from inaki.channels.gateway.wiring import (
    build_gateway_channel,
    build_gateway_device_tools,
    build_gateway_outbound,
)
from inaki.channels.telegram.wiring import (
    TelegramAgentResources,
    build_broadcast,
    build_channel,
    build_telegram_bot_ports,
    build_telegram_file_repo,
    build_telegram_outbound,
    build_telegram_tools,
)
from inaki.config.channels import registered_channel
from inaki.config import AgentConfig, AgentRegistry, GlobalConfig
from inaki.config.home import get_inaki_home
from inaki.config.runtime_overrides import RuntimeOverrides
from inaki.config.wiring import build_config_tool
from inaki.embedding.cache import SqliteEmbeddingCache
from inaki.embedding.wiring import EmbeddingProviderFactory
from inaki.kernel.domain.channel_outbound_registry import ChannelOutboundRegistry
from inaki.kernel.domain.channel_router import ChannelFallbackSettings, ChannelRouter
from inaki.kernel.domain.outbound_kind import OutboundKind
from inaki.kernel.ports.agent_avatar_port import IAgentAvatars
from inaki.kernel.ports.channel_port import IChannel
from inaki.kernel.ports.embedding_port import IEmbeddingProvider
from inaki.kernel.ports.identity_port import IIdentityGate, IIdentityRelabeler
from inaki.kernel.ports.llm_port import ILLMProvider
from inaki.kernel.ports.memory_port import IMemoryRepository
from inaki.kernel.ports.scope_registry_port import IScopeRegistry
from inaki.kernel.ports.tool_config_port import IToolConfigStore
from inaki.kernel.ports.tool_port import IToolExecutor
from inaki.kernel.ports.turn_tracer_port import ITurnTracer, NullTurnTracer
from inaki.kernel.conversation_history import ConversationHistory
from inaki.kernel.run_agent import RunAgentUseCase
from inaki.kernel.run_agent_one_shot import RunAgentOneShotUseCase
from inaki.identity.domain.user import Link
from inaki.identity.use_cases.relabel import RelabelLinkUseCase
from inaki.identity.wiring import (
    Identity,
    build_delivery,
    build_identity,
    build_relabel_link,
    build_users_tool,
)
from inaki.knowledge.wiring import KnowledgeBundle, build_knowledge, build_knowledge_tools
from inaki.llm.wiring import LLMProviderFactory
from inaki.memory.adapters.sqlite_history_store import SQLiteHistoryStore
from inaki.memory.use_cases.digest import DigestWriter
from inaki.memory.wiring import (
    MemoryJobs,
    MemorySubAgent,
    build_consolidate_all,
    build_digest_writer,
    build_digest_regenerator,
    build_history_store,
    build_memory_jobs,
    build_memory_repo,
    build_memory_tools,
    build_relabeler,
    wire_memory_sub_agents,
)
from inaki.observability import JsonlTurnTracer, is_debug_enabled, startup_event
from inaki.perception.ports.transcription import ITranscriptionProvider
from inaki.perception.use_cases.process_photo import ProcessPhotoUseCase
from inaki.perception.use_cases.transcribe_audio import TranscribeAudioUseCase
from inaki.perception.wiring import (
    PhotosSingletons,
    TranscriptionProviderFactory,
    build_photos_for_agent,
    build_photos_singletons,
    build_transcribe_audio,
)
from inaki.scheduler.ports.use_case import IManualTaskRunner
from inaki.scheduler.wiring import (
    SchedulerBundle,
    build_dispatch_ports,
    build_scheduler,
    build_scheduler_tool,
)
from inaki.shared.channel_context import (
    ChannelContext,
    TurnScope,
    current_channel_context,
    current_turn_scope,
)
from inaki.shared.errors import ConfigError
from inaki.shared.identity import IdentityScope
from inaki.skills.yaml_skill_repo import YamlSkillRepository
from inaki.tools.builtin.file_delivery import FileDelivery
from inaki.tools.builtin.send_artifact import SendArtifactTool
from inaki.tools.builtin.send_file import SendFileTool
from inaki.tools.registry import ToolRegistry
from inaki.tools.wiring import build_builtin_tools, build_tool_config_store, resolve_workspace

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Estructuras privadas del ensamblador
# ---------------------------------------------------------------------------


@dataclass
class _Draft:
    """Un agente EN CONSTRUCCIÓN. Mutable a propósito y privado a propósito: las
    pasadas 3 y 4 lo completan; la pasada 5 lo congela en un ``AgentRuntime``."""

    cfg: AgentConfig
    llm: ILLMProvider
    embedder: IEmbeddingProvider
    memory: IMemoryRepository
    history: SQLiteHistoryStore
    skills: YamlSkillRepository
    tools: ToolRegistry
    knowledge: KnowledgeBundle
    transcribe_audio: TranscribeAudioUseCase | None
    run_agent: RunAgentUseCase
    run_agent_one_shot: RunAgentOneShotUseCase
    conversation: ConversationHistory
    jobs: MemoryJobs
    scope_registry: IScopeRegistry
    tracer: ITurnTracer
    # El MISMO ``DigestWriter`` que usan la tool ``memory`` y la consolidación: el
    # reetiquetador de identidad regenera el digest con su formato y su ruta.
    digest: DigestWriter
    # ``workspace.path`` efectivo (el que ya resolvieron las file tools): la raíz donde la
    # cola de background crea el workdir de las delegaciones de este agente.
    workspace: Path
    outbounds: ChannelOutboundRegistry = field(default_factory=ChannelOutboundRegistry)
    # pasada 3
    scheduler: tuple[SchedulerBundle, str] | None = None
    process_photo: ProcessPhotoUseCase | None = None
    telegram: TelegramAgentResources | None = None
    telegram_file_repo: IFileRecordRepo | None = None
    telegram_file_downloader: IFileDownloader | None = None

    # Lo que la sección de descubrimiento de la delegación lee de un target.
    @property
    def name(self) -> str:
        return self.cfg.name

    @property
    def description(self) -> str:
        return self.cfg.description

    @property
    def tool_names(self) -> list[str]:
        return list(self.tools._tools.keys())


class _LateRelabeler:
    """Enlace tardío del reetiquetado de vínculos (``ILinkRelabeler``).

    La identidad se construye en la pasada 2, pero su reetiquetador necesita el almacén
    de esa misma identidad Y el reetiquetador de cada agente (pasada 3): el objeto es el
    mismo, el destino llega después (``_wire_identity``), como los dicts de ``_Registries``.
    """

    def __init__(self) -> None:
        self._target: RelabelLinkUseCase | None = None

    def link(self, target: RelabelLinkUseCase) -> None:
        self._target = target

    async def execute(self, link: Link) -> bool:
        if self._target is None:
            raise RuntimeError("El reetiquetado de identidad no se enlazó (ensamblado incompleto).")
        return await self._target.execute(link)


@dataclass
class _Registries:
    """Enlace tardío: dicts que se entregan vacíos en la pasada 2 y se rellenan al final."""

    agents: dict[str, AgentRuntime] = field(default_factory=dict)
    bots: dict[str, TelegramBot] = field(default_factory=dict)
    links: dict[str, object] = field(default_factory=dict)
    """Enlace tardío genérico, por NOMBRE de canal: lo que un canal global (uno por
    proceso) entrega al construirse y las tools/outbounds por agente resuelven en
    runtime. Telegram sigue en ``bots`` (un bot por agente, campo de su runtime)."""
    outbounds: dict[str, ChannelOutboundRegistry] = field(default_factory=dict)


class _TurnContext:
    """Lo que las tools y ``delegate`` piden del "container llamador": el
    ``ChannelContext`` y el scope de historial del turno en curso (dos
    ``ContextVar`` task-safe)."""

    @staticmethod
    def get_channel_context() -> ChannelContext | None:
        return current_channel_context()

    @staticmethod
    def get_turn_scope() -> TurnScope | None:
        return current_turn_scope()

    @staticmethod
    def get_identity() -> IdentityScope | None:
        """Scope de la tool ``memory`` en el turno en curso.

        Con identidad del turno (informada por el canal o guardada para la
        conversación) es esa: la misma clave con la que el turno lee el digest.
        Sin identidad, exactamente lo de antes de la identidad: con
        ``ChannelContext``, su conversación ``(channel_type, chat_id or "")``; sin
        él (scheduler, ``[bg-N]``, ``agent_send``), ``None`` = el recuerdo global,
        sin filtro de scope.
        """
        scope = current_turn_scope()
        if scope is not None and scope.identity is not None:
            return scope.identity
        ctx = current_channel_context()
        if ctx is None:
            return None
        return IdentityScope(ctx.channel_type, ctx.chat_id or "")


turn_context = _TurnContext()


@dataclass(frozen=True)
class _Harness:
    """Lo que la pasada 2 produce y las pasadas 3-5 consumen."""

    router: ChannelRouter
    dispatcher: LLMDispatcherAdapter
    background_queue: object
    consolidate_all: object
    scheduler: SchedulerBundle
    photos: PhotosSingletons | None
    telegram_file_repo: IFileRecordRepo | None
    # Identidad harness-global. ``identity.identify`` es el ``IIdentityGate`` que la
    # pasada 4 entrega a los canales (``build_telegram_bot_ports``).
    identity: Identity
    late_relabeler: _LateRelabeler


# ---------------------------------------------------------------------------
# Entrada
# ---------------------------------------------------------------------------


def assemble(
    global_config: GlobalConfig,
    registry: AgentRegistry,
    config_dir: Path | None = None,
    overrides: RuntimeOverrides | None = None,
    backup_jobs: BackupJobs | None = None,
) -> HarnessRuntime:
    """Construye el proceso entero a partir de la config validada. Ver el módulo.

    ``backup_jobs`` son las exportaciones en segundo plano: estado del PROCESO como
    ``overrides`` (las crea ``run_daemon_mode`` y sobreviven al reload, así una
    exportación en curso no se corta). Con ellas, los agentes regulares reciben la tool
    ``backup`` y el admin server los endpoints de descarga; sin ellas (``inaki chat``,
    tests) no hay tool ``backup``: el CLI tiene ``inaki backup``.

    ``overrides`` es el store de ``config set`` (estado del PROCESO, no
    del runtime: lo crea ``run_daemon_mode`` y sobrevive al reload). Con store, los agentes
    regulares reciben la tool ``config`` con la operación ``set`` y el ``DaemonReloader``
    descarta ese store en un reload manual. Sin store (``inaki chat``, tests) no hay reload
    que aplique un cambio, así que ``config`` se construye de solo lectura.
    """
    # 0. Estado compartido
    resolved_config_dir = config_dir or get_inaki_home() / "config"
    tool_config_store = build_tool_config_store(resolved_config_dir)
    scope_registry: IScopeRegistry = InMemoryScopeRegistryAdapter()
    tracer: ITurnTracer = (
        JsonlTurnTracer(get_inaki_home() / "debug" / "turns")
        if is_debug_enabled(global_config.app.debug)
        else NullTurnTracer()
    )
    reloader = DaemonReloader(overrides)
    registries = _Registries()
    # ``tool -> extensión compartida`` de las tools que de verdad se registraron: lo llena
    # la pasada 1 y lo lee el catálogo del backup para sugerir extensiones.
    tool_owner: dict[str, str] = {}
    backup = (
        BackupService(
            backup_jobs,
            home=get_inaki_home(),
            global_cfg=global_config,
            registry=registry,
            tool_owner=tool_owner,
            retention_days=global_config.backup.retention_days,
        )
        if backup_jobs is not None
        else None
    )
    registered_owners: dict[str, str] = {}

    # 1. Por agente
    # Antes de construir: un choque de nombres entre extensiones aborta sin
    # haber importado nada.
    private_exts = verify_private_exts(
        global_config.app.ext_dirs,
        {
            cfg.id: ext
            for cfg in registry.list_regular()
            if (ext := registry.private_ext(cfg.id)) is not None
        },
    )
    drafts: dict[str, _Draft] = {}
    for agent_cfg in registry.list_all():
        try:
            drafts[agent_cfg.id] = _build_agent(
                agent_cfg,
                global_config,
                private_ext=private_exts.get(agent_cfg.id),
                agent_dir=registry.agent_dir(agent_cfg.id),
                tool_config_store=tool_config_store,
                scope_registry=scope_registry,
                tracer=tracer,
                overrides=overrides,
                reloader=reloader,
                with_config_set=not registry.is_sub_agent(agent_cfg.id),
                backup=None if registry.is_sub_agent(agent_cfg.id) else backup,
                tool_owner=registered_owners,
            )
            logger.info("Agente '%s' construido", agent_cfg.id)
        except Exception as exc:
            raise ConfigError(
                f"Agente '{agent_cfg.id}': no se pudo construir. "
                f"El agente quedaría declarado pero inexistente. Detalle: {exc}"
            ) from exc
    registries.outbounds.update({aid: b.outbounds for aid, b in drafts.items()})
    # Solo las compartidas: una extensión privada viaja con su agente, y ``--ext`` (o el
    # campo ``extensions``) solo acepta las compartidas.
    shared_exts = {
        name for ext_dir in global_config.app.ext_dirs for name in extensions_in(Path(ext_dir))
    }
    tool_owner.update({t: e for t, e in registered_owners.items() if e in shared_exts})

    # 2. Harness
    harness = _build_harness(global_config, registry, drafts, registries)

    # 3. Cruzar
    for agent_id, draft in drafts.items():
        if registry.is_sub_agent(agent_id):
            continue
        _wire_delegation(draft, global_config, registry, drafts, harness)
        _wire_scheduler(draft, global_config, harness)
        _wire_broadcast(draft)
        _wire_photos(draft, global_config, harness)
        for channel_name in _PER_AGENT_CHANNELS:
            if draft.cfg.is_channel_active(channel_name.name):
                channel_name.wire(draft, global_config, harness, registries)
        _wire_send_file(draft, global_config)
    _wire_memory_sub_agents(global_config, registry, drafts)
    relabel_link = _wire_identity(registry, drafts, harness, global_config)

    # 4. Canales
    _log_disabled_channels(registry)
    channels = _build_channels(registry, drafts, registries, reloader, harness.identity.identify)

    # 5. Ensamblar
    avatars = build_agent_avatars(registry.agent_dir)
    for agent_id, draft in drafts.items():
        registries.agents[agent_id] = _freeze(draft)
    channels.extend(
        _build_global_channels(
            global_config, registry, registries, harness.identity.identify, reloader, avatars
        )
    )
    return HarnessRuntime(
        global_config=global_config,
        registry=registry,
        agents=dict(registries.agents),
        channels=tuple(channels),
        scheduler=harness.scheduler,
        background_queue=harness.background_queue,  # type: ignore[arg-type]
        consolidate_all=harness.consolidate_all,  # type: ignore[arg-type]
        router=harness.router,
        dispatcher=harness.dispatcher,
        reloader=reloader,
        tool_config_store=tool_config_store,
        scope_registry=scope_registry,
        tracer=tracer,
        telegram_bots=registries.bots,
        identity=harness.identity,
        relabel_link=relabel_link,
        avatars=avatars,
        backup=backup,
        digest_regenerators=tuple(
            build_digest_regenerator(b.cfg, memory=b.memory, digest=b.digest)
            for agent_id, b in drafts.items()
            if not registry.is_sub_agent(agent_id)
        ),
    )


# ---------------------------------------------------------------------------
# 1. Por agente
# ---------------------------------------------------------------------------


def verify_construction(global_cfg: GlobalConfig, agents: list[AgentConfig]) -> None:
    """Etapa 2 de la validación de ``config`` (``set``): ¿se podrían construir los adapters?

    Para CADA agente (el mismo conjunto que construye la pasada 1) resuelve adapter y
    credenciales de su LLM, del LLM de memoria cuando es distinto y del embedding, con
    ``verify()`` de las factories: la primera mitad de ``create``, SIN instanciar
    nada (``verify`` no es construir). Lo compone el composition root porque
    ``config`` no puede importar ``llm`` ni ``embedding``.

    Raises:
        ConfigError: el adapter no existe o falta una credencial.
    """
    for cfg in agents:
        LLMProviderFactory.verify(cfg.llm, cfg.providers)
        memory_llm = cfg.memories.merged_llm_config(cfg.llm)
        if memory_llm != cfg.llm:
            LLMProviderFactory.verify(memory_llm, cfg.providers)
        EmbeddingProviderFactory.verify(cfg.embedding, cfg.providers)


def _build_agent(
    cfg: AgentConfig,
    global_cfg: GlobalConfig,
    *,
    private_ext: Path | None = None,
    agent_dir: Path | None = None,
    tool_config_store: IToolConfigStore,
    scope_registry: IScopeRegistry,
    tracer: ITurnTracer,
    overrides: RuntimeOverrides | None = None,
    reloader: DaemonReloader | None = None,
    with_config_set: bool = False,
    backup: BackupService | None = None,
    tool_owner: dict[str, str] | None = None,
) -> _Draft:
    embedder = EmbeddingProviderFactory.create(cfg.embedding, cfg.providers)
    cache = SqliteEmbeddingCache(cfg.embedding.cache_filename)
    llm = LLMProviderFactory.create(cfg.llm, cfg.providers)
    memory = build_memory_repo(cfg, embedder)
    history = build_history_store(cfg)
    # Un solo DigestWriter por agente: lo comparten la tool `memory` (create/update/
    # delete en vivo) y el job de consolidación nocturna — mismo renderer, mismo
    # fichero por scope (ver docstring de build_memory_jobs).
    digest = build_digest_writer(cfg, memory, agent_dir=agent_dir or "")
    skills = YamlSkillRepository(embedder=embedder, cache=cache, dimension=cfg.embedding.dimension)
    tools = ToolRegistry(embedder=embedder, cache=cache, dimension=cfg.embedding.dimension)

    # Tools built-in: cada módulo arma las suyas; acá solo se registran.
    workspace = resolve_workspace(cfg)
    knowledge = build_knowledge(
        global_cfg,
        cfg,
        memory=memory,
        embedder=embedder,
        get_identity=turn_context.get_identity,
    )
    # El outbound se crea ANTES que las tools: `config` (operación `set`) lo consulta
    # (perezosamente, al aceptar un cambio) para saber si el chat de origen puede recibir el aviso.
    outbounds = ChannelOutboundRegistry()
    for tool in (
        *build_knowledge_tools(knowledge, embedder),
        *build_memory_tools(
            cfg,
            memory=memory,
            embedder=embedder,
            history=history,
            get_identity=turn_context.get_identity,
            digest=digest,
        ),
        *build_builtin_tools(cfg, workspace=workspace),
        # Solo los agentes REGULARES reciben la operación `set`: el store se aplica a
        # `runtime_per_agent`, que no llega a los sub-agentes; una tool que aceptara un
        # cambio para ellos lo guardaría sin que nada lo aplique. Sin `reloader`, `config`
        # se construye de solo lectura.
        build_config_tool(
            global_cfg,
            cfg,
            overrides,
            reloader=reloader if overrides is not None and with_config_set else None,
            verify_construction=verify_construction,
            get_channel_context=turn_context.get_channel_context,
            has_outbound=lambda channel_name: outbounds.supports(channel_name, OutboundKind.TEXT),
        ),
    ):
        tools.register(tool)
    if backup is not None:
        # Con los builtins, ANTES de las extensiones: en un agente regular, una extensión
        # que se llame ``backup`` se saltea por colisión (gana el builtin). Un sub-agente no
        # tiene builtin ``backup``, así que ahí sí la carga y ``tool_owner`` se la atribuye.
        # La entrega del ZIP a la conversación usa el núcleo de ``send_file``: el registro
        # de outbounds se llena después (cableado por canal) y se lee al ejecutar.
        sender = ChannelFileSender(
            FileDelivery(
                outbounds,
                turn_context.get_channel_context,
                get_turn_scope=turn_context.get_turn_scope,
                tool_calls_persisted=cfg.chat_history.persist_tool_calls,
                max_bytes_by_channel=_file_limits(global_cfg),
            )
        )
        tools.register(build_backup_tool(backup, sender))
    # Las compartidas primero: ante una tool con el mismo nombre gana la
    # compartida (`register_extensions` saltea la segunda con WARNING).
    ext_dirs = [*global_cfg.app.ext_dirs, *([str(private_ext)] if private_ext else [])]
    register_extensions(
        ext_dirs,
        tools=tools,
        skills=skills,
        knowledge_sources=knowledge.sources,
        config_store=tool_config_store,
        agent_cfg=cfg,
        global_cfg=global_cfg,
        embedder=embedder,
        owners=tool_owner,
    )

    transcription = resolve_transcription(cfg)
    transcribe_audio = (
        build_transcribe_audio(transcription, cfg.transcription)
        if transcription is not None and cfg.transcription is not None
        else None
    )
    run_agent = RunAgentUseCase(
        llm=llm,
        memory=memory,
        embedder=embedder,
        skills=skills,
        history=history,
        tools=tools,
        settings=build_run_agent_settings(
            cfg, user_timezone=global_cfg.user.timezone, agent_dir=agent_dir or ""
        ),
        knowledge_orchestrator=knowledge.orchestrator,
        scope_registry=scope_registry,
        tracer=tracer,
    )
    run_agent_one_shot = RunAgentOneShotUseCase(
        llm=llm,
        tools=tools,
        settings=build_one_shot_settings(cfg),
        tracer=tracer,
    )
    jobs = build_memory_jobs(
        cfg, base_llm=llm, memory=memory, embedder=embedder, history=history, digest=digest
    )
    return _Draft(
        cfg=cfg,
        llm=llm,
        embedder=embedder,
        memory=memory,
        history=history,
        skills=skills,
        tools=tools,
        knowledge=knowledge,
        transcribe_audio=transcribe_audio,
        run_agent=run_agent,
        run_agent_one_shot=run_agent_one_shot,
        conversation=ConversationHistory(history, cfg.id),
        jobs=jobs,
        scope_registry=scope_registry,
        tracer=tracer,
        digest=digest,
        workspace=workspace,
        outbounds=outbounds,
    )


def resolve_transcription(cfg: AgentConfig) -> ITranscriptionProvider | None:
    """Si el agente transcribe lo decide su bloque ``transcription`` (o el global que
    hereda), como ``photos.enabled``: sin bloque o sin ``enabled: true`` → ``None``.
    Los canales no opinan; el que recibe audio y no tiene transcriptor deja el
    marcador ``@audio`` sin turno."""
    if cfg.transcription is None or not cfg.transcription.enabled:
        return None
    return TranscriptionProviderFactory.create(cfg.transcription, cfg.providers)


# ---------------------------------------------------------------------------
# 2. Harness
# ---------------------------------------------------------------------------


def _build_harness(
    global_cfg: GlobalConfig,
    registry: AgentRegistry,
    drafts: dict[str, _Draft],
    registries: _Registries,
) -> _Harness:
    scheduler_cfg = global_cfg.scheduler

    def _outbounds_of(agent_id: str | None) -> ChannelOutboundRegistry | None:
        if agent_id and agent_id in registries.outbounds:
            return registries.outbounds[agent_id]
        for outbounds in registries.outbounds.values():
            if outbounds.list_channels():
                return outbounds
        return None

    router = ChannelRouter(
        resolve_outbounds=_outbounds_of,
        fallback=ChannelFallbackSettings(
            default=scheduler_cfg.channel_fallback.default,
            overrides=dict(scheduler_cfg.channel_fallback.overrides),
        ),
        hardcoded_fallback=f"file://{scheduler_cfg.fallback_log_filename}",
    )
    # UNA instancia del dispatcher entre scheduler y cola de background: comparten
    # el dict de locks por scope (REQ-BGD-6). Resuelve agentes por enlace tardío.
    dispatcher = LLMDispatcherAdapter(registries.agents)

    def _resolve_one_shot(caller_id: str, target_id: str) -> RunAgentOneShotUseCase | None:
        caller = registries.agents.get(caller_id)
        raw = registry.get_sub_agent_raw(target_id)
        if caller is None or raw is None:
            return None
        return build_ephemeral_child(
            raw,
            caller_cfg=caller.agent_config,
            caller_llm=caller.llm,
            tools=caller.tools,
            tracer=caller.tracer,
        )

    # La cola es harness-global; los workspaces y el flag ``grant_workdir`` son per-agente
    # (del que DELEGA): el composition root los reparte. Solo los agentes regulares delegan,
    # así que los sub-agentes no aportan raíz. Estático por ensamblado: ``/reload`` y
    # ``config set`` reensamblan.
    regular = {aid: b for aid, b in drafts.items() if not registry.is_sub_agent(aid)}
    background_queue = build_background_queue(
        dispatcher=dispatcher,
        one_shot_resolver=_resolve_one_shot,
        result_sender=router,
        store=build_background_task_store(data_db_path(global_cfg, BACKGROUND_TASKS_DB)),
        workspaces={aid: b.workspace for aid, b in regular.items()},
        with_workdir=[
            aid
            for aid, b in regular.items()
            if b.cfg.delegation.enabled and b.cfg.delegation.grant_workdir
        ],
    )
    consolidate_all = build_consolidate_all(
        {aid: b.jobs.consolidate for aid, b in drafts.items() if b.jobs.consolidate},
        delay_seconds=global_cfg.memories.consolidation.delay_seconds,
    )
    scheduler = build_scheduler(
        global_cfg,
        dispatch=build_dispatch_ports(
            channel_sender=router,
            llm_dispatcher=dispatcher,
            consolidate_all=consolidate_all,
            reconcilers={aid: b.jobs.reconcile for aid, b in drafts.items() if b.jobs.reconcile},
        ),
    )

    photos: PhotosSingletons | None = None
    photos_cfg = getattr(global_cfg, "photos", None)
    if photos_cfg is not None and photos_cfg.enabled:
        try:
            photos = build_photos_singletons(
                photos_cfg, faces_db_path=data_db_path(global_cfg, FACES_DB)
            )
            logger.info("Photos singletons inicializados (vision=lazy)")
        except Exception as exc:
            logger.error(
                "Reconocimiento facial y descripción de escena QUEDAN DESHABILITADOS "
                "para TODOS los agentes — no se pudieron inicializar los singletons "
                "de photos: %s",
                exc,
            )

    telegram_file_repo: IFileRecordRepo | None = None
    if any(active_telegram_config(cfg) is not None for cfg in registry.list_regular()):
        telegram_file_repo = build_telegram_file_repo(data_db_path(global_cfg, TELEGRAM_FILES_DB))

    late_relabeler = _LateRelabeler()
    identity = build_identity(
        global_cfg.identity,
        relabeler=late_relabeler,
        delivery=build_delivery(router),
    )

    return _Harness(
        router=router,
        dispatcher=dispatcher,
        background_queue=background_queue,
        consolidate_all=consolidate_all,
        scheduler=scheduler,
        photos=photos,
        telegram_file_repo=telegram_file_repo,
        identity=identity,
        late_relabeler=late_relabeler,
    )


# ---------------------------------------------------------------------------
# 3. Cruzar
# ---------------------------------------------------------------------------


def _wire_delegation(
    b: _Draft,
    global_cfg: GlobalConfig,
    registry: AgentRegistry,
    drafts: dict[str, _Draft],
    harness: _Harness,
) -> None:
    """Registra ``delegate``, ``background_tasks`` y la sección de descubrimiento
    si la delegación está habilitada y hay sub-agentes elegibles (REQ-DG-1: sin
    tool, nunca en los schemas)."""
    if not b.cfg.delegation.enabled:
        return
    targets = [cfg.id for cfg in registry.list_sub_agents()]
    if b.cfg.delegation.allowed_targets:
        allowed = set(b.cfg.delegation.allowed_targets)
        targets = [t for t in targets if t in allowed]
    if not targets:
        logger.debug("Agente '%s': delegación sin sub-agentes elegibles", b.cfg.id)
        return
    try:
        build_child = _child_builder(b, global_cfg, registry)
        b.tools.register(
            build_delegate_tool(
                b.cfg.delegation,
                allowed_targets=targets,
                build_child=build_child,
                caller_agent_id=b.cfg.id,
                caller=turn_context,
                queue=harness.background_queue,  # type: ignore[arg-type]
            )
        )
        b.tools.register(
            build_background_tasks_tool(
                harness.background_queue,  # type: ignore[arg-type]
                caller_agent_id=b.cfg.id,
            )
        )
        b.run_agent.set_background_queue(harness.background_queue)  # type: ignore[arg-type]
        section = build_discovery_section(
            b.cfg.id,
            targets,
            get_sub_agent_raw=registry.get_sub_agent_raw,
            describe_agent=drafts.get,
        )
        if section:
            b.run_agent.set_extra_system_sections([section])
    except Exception as exc:
        raise ConfigError(
            f"Agente '{b.cfg.id}': falló el wiring de delegación. El agente "
            f"declara 'delegation' pero no podría delegar. Detalle: {exc}"
        ) from exc
    logger.info("Agente '%s': delegation wired (sub_agents=%s)", b.cfg.id, targets)


def _child_builder(
    b: _Draft, global_cfg: GlobalConfig, registry: AgentRegistry
) -> Callable[[str], RunAgentOneShotUseCase | None]:
    """Un hijo efímero por delegación, resuelto contra ESTE caller. Cierra sobre
    valores (config, llm, tools, tracer), no sobre el borrador."""
    caller_cfg, caller_llm, tools, tracer = b.cfg, b.llm, b.tools, b.tracer

    def _build_child(target_id: str) -> RunAgentOneShotUseCase | None:
        raw = registry.get_sub_agent_raw(target_id)
        if raw is None:
            return None
        return build_ephemeral_child(
            raw,
            caller_cfg=caller_cfg,
            caller_llm=caller_llm,
            tools=tools,
            tracer=tracer,
        )

    return _build_child


def _wire_scheduler(b: _Draft, global_cfg: GlobalConfig, harness: _Harness) -> None:
    try:
        b.tools.register(
            build_scheduler_tool(
                use_case=harness.scheduler.use_case,
                runner=harness.scheduler.service,
                agent_id=b.cfg.id,
                user_timezone=global_cfg.user.timezone,
                get_channel_context=turn_context.get_channel_context,
            )
        )
    except Exception as exc:
        raise ConfigError(
            f"Agente '{b.cfg.id}': falló el wiring del scheduler. Sus tareas "
            f"programadas no se ejecutarían. Detalle: {exc}"
        ) from exc
    b.scheduler = (harness.scheduler, global_cfg.user.timezone)


def _wire_broadcast(b: _Draft) -> None:
    """Rate limiter de grupos, egress y transporte de broadcast (nota
    ``broadcast-arranque-observable``: un fallo acá aborta, no degrada)."""
    try:
        b.telegram = build_broadcast(b.cfg)
    except Exception as exc:
        raise ConfigError(
            f"Agente '{b.cfg.id}': falló el wiring de broadcast/grupos. Detalle: {exc}"
        ) from exc


def _wire_photos(b: _Draft, global_cfg: GlobalConfig, harness: _Harness) -> None:
    """Fotos degradan por agente: si algo falla, ESTE agente no analiza fotos y el
    resto arranca normal. El operador lee QUÉ capacidad perdió y por qué."""
    photos_cfg = getattr(global_cfg, "photos", None)
    if photos_cfg is None or not photos_cfg.enabled:
        return
    if harness.photos is None:
        logger.warning(
            "Agente '%s': vision o face_registry no disponibles — photos wiring omitido",
            b.cfg.id,
        )
        return
    try:
        assembled = build_photos_for_agent(
            b.cfg,
            photos_cfg,
            harness.photos,
            get_channel_context=turn_context.get_channel_context,
            tracer=b.tracer,
        )
    except Exception as exc:
        logger.error(
            "Agente '%s': el procesamiento de fotos QUEDA DESHABILITADO — %s. "
            "El resto del agente arranca normal; las fotos entrantes no se analizan.",
            b.cfg.id,
            exc,
        )
        return
    b.process_photo = assembled.process_photo
    for tool in assembled.tools:
        b.tools.register(tool)
    logger.info(
        "Agente '%s': photos wired (scene_provider=%s, %d face tools)",
        b.cfg.id,
        (b.cfg.photos.scene if b.cfg.photos else photos_cfg.scene).provider,
        len(assembled.tools),
    )


@dataclass(frozen=True)
class _PerAgentChannel:
    """Cableado de la pasada 3 de un canal que vive POR AGENTE: registra su outbound
    y sus tools en el borrador. Corre solo para los agentes con el canal activo
    (``AgentConfig.is_channel_active``); la firma es la de ``_wire_telegram_tools``."""

    name: str
    wire: Callable[["_Draft", GlobalConfig, "_Harness", _Registries], None]


@dataclass(frozen=True)
class _GlobalChannel:
    """Constructor de un canal GLOBAL (un listener por proceso, config en
    ``listeners.<nombre>``). ``construir(listener, agentes, identity_gate, reloader, avatars)`` recibe
    el bloque del listener, SOLO los agentes regulares con el canal activo, la
    compuerta de identidad, el ``DaemonReloader`` del proceso y el port de avatares; devuelve el ``IChannel`` que el daemon arranca."""

    name: str
    build: Callable[
        [Any, Mapping[str, AgentRuntime], IIdentityGate, DaemonReloader, IAgentAvatars], IChannel
    ]


def _wire_telegram_tools(
    b: _Draft, global_cfg: GlobalConfig, harness: _Harness, registries: _Registries
) -> None:
    """El egress del canal y las tools que dependen del bot, para agentes con el canal activo.
    El bot se resuelve por enlace tardío: existe recién en la pasada 4."""
    if active_telegram_config(b.cfg) is None:
        return
    agent_id = b.cfg.id

    def _get_bot() -> object | None:
        return registries.bots.get(agent_id)

    try:
        b.outbounds.register(
            build_telegram_outbound(
                get_telegram_bot=_get_bot,
                history=b.history,
                agent_id=agent_id,
                egress=b.telegram.egress if b.telegram else None,
                thinking_indicator=global_cfg.channels.thinking_indicator,
            )
        )
        if harness.telegram_file_repo is None:
            logger.warning(
                "Agente '%s': telegram_file_repo es None — tools no registradas", agent_id
            )
            return
        assembled = build_telegram_tools(
            b.cfg,
            outbounds=b.outbounds,
            get_telegram_bot=_get_bot,
            file_repo=harness.telegram_file_repo,
            get_channel_context=turn_context.get_channel_context,
        )
    except Exception as exc:
        raise ConfigError(
            f"Agente '{agent_id}': falló el wiring de las tools de Telegram. "
            f"El agente tiene canal telegram pero no podría usarlas. Detalle: {exc}"
        ) from exc
    b.telegram_file_repo = harness.telegram_file_repo
    b.telegram_file_downloader = assembled.downloader
    for tool in assembled.tools:
        b.tools.register(tool)
    logger.info(
        "Agente '%s': send_to_telegram + send_telegram_message + download_from_telegram registradas",
        agent_id,
    )


def _wire_gateway(
    b: _Draft, global_cfg: GlobalConfig, harness: _Harness, registries: _Registries
) -> None:
    """El egress del gateway del agente (destinos proactivos) y sus tools de dispositivo: las
    declara cada dispositivo, así que salen de una fuente por turno. El canal global se
    resuelve por enlace tardío: existe recién en la pasada 5."""

    def _channel() -> object | None:
        return registries.links.get("gateway")

    b.outbounds.register(build_gateway_outbound(_channel, history=b.history, agent_id=b.cfg.id))
    b.tools.add_turn_source(
        build_gateway_device_tools(
            _channel,
            turn_context.get_turn_scope,
            directory=harness.identity.store,
            agent_id=b.cfg.id,
            agent_name=b.cfg.name,
            workspace=str(b.workspace),
            # ``_wire_photos`` corre antes: sin fotos, la imagen se entrega sin descripción.
            describe=b.process_photo.describe_scene if b.process_photo else None,
            reserved=b.tools.reserves,
        )
    )


_SEND_FILE_CHANNELS = ("gateway", "telegram")
"""Canales cuyo outbound sirve ``send_file`` y ``send_artifact`` (los que hoy entregan
ficheros al usuario)."""


def _file_limits(global_cfg: GlobalConfig) -> dict[str, int]:
    """Tope de peso por canal de las tools que entregan ficheros (``send_file``,
    ``send_artifact``, ``backup``): el del gateway sale de
    ``listeners.gateway.max_agent_file_mb``."""
    listener = global_cfg.listener("gateway", GatewayListenerConfig) or GatewayListenerConfig()
    return {"gateway": listener.max_agent_file_mb * 1024 * 1024}


def _wire_send_file(b: _Draft, global_cfg: GlobalConfig) -> None:
    """``send_file`` y ``send_artifact``: las tools agnósticas de canal que entregan ficheros,
    para el agente con outbound de gateway y/o Telegram (corre DESPUÉS de los cableados por
    canal, que registran el outbound). Comparten el núcleo de entrega y el tope de peso del
    gateway, que sale de ``listeners.gateway.max_agent_file_mb``."""
    channels = set(b.outbounds.list_channels())
    if not channels & set(_SEND_FILE_CHANNELS):
        return
    max_bytes_by_channel = _file_limits(global_cfg)
    b.tools.register(
        SendFileTool(
            registry=b.outbounds,
            workspace=b.workspace,
            containment=b.cfg.workspace.containment,
            get_channel_context=turn_context.get_channel_context,
            get_turn_scope=turn_context.get_turn_scope,
            tool_calls_persisted=b.cfg.chat_history.persist_tool_calls,
            max_bytes_by_channel=max_bytes_by_channel,
        )
    )
    b.tools.register(
        SendArtifactTool(
            registry=b.outbounds,
            workspace=b.workspace,
            get_channel_context=turn_context.get_channel_context,
            get_turn_scope=turn_context.get_turn_scope,
            tool_calls_persisted=b.cfg.chat_history.persist_tool_calls,
            max_bytes_by_channel=max_bytes_by_channel,
        )
    )


_PER_AGENT_CHANNELS: tuple[_PerAgentChannel, ...] = (
    _PerAgentChannel("telegram", _wire_telegram_tools),
    _PerAgentChannel("gateway", _wire_gateway),
)
"""Canales con cableado por agente (pasada 3). Un canal nuevo agrega UNA entrada."""

_GLOBAL_CHANNELS: tuple[_GlobalChannel, ...] = (_GlobalChannel("gateway", build_gateway_channel),)
"""Canales globales (pasada 5, tras congelar los agentes). Un canal nuevo agrega UNA entrada."""


def _wire_memory_sub_agents(
    global_cfg: GlobalConfig, registry: AgentRegistry, drafts: dict[str, _Draft]
) -> None:
    candidates = {
        aid: MemorySubAgent(one_shot=b.run_agent_one_shot, system_prompt=b.cfg.system_prompt)
        for aid, b in drafts.items()
    }
    for agent_id, b in drafts.items():
        if registry.is_sub_agent(agent_id):
            continue
        wire_memory_sub_agents(
            agent_id,
            b.jobs,
            b.cfg.memories,
            agents=candidates,
            is_sub_agent=registry.is_sub_agent,
            max_iterations=global_cfg.delegation.max_iterations_per_sub,
            timeout_seconds=global_cfg.delegation.timeout_seconds,
        )


def _gateway_fingerprint(global_cfg: GlobalConfig) -> Callable[[], str | None]:
    """La huella del certificado del gateway, leída al pedirla: el canal la genera al
    arrancar, que es DESPUÉS de cablear las tools."""
    from inaki.channels.gateway.tls import cert_fingerprint, load_certificate

    listener = global_cfg.listener("gateway", GatewayListenerConfig) or GatewayListenerConfig()
    tls_dir = Path(listener.tls_dir)

    def read() -> str | None:
        cert = load_certificate(tls_dir)
        return cert_fingerprint(cert) if cert is not None else None

    return read


def _wire_identity(
    registry: AgentRegistry, drafts: dict[str, _Draft], harness: _Harness, global_cfg: GlobalConfig
) -> RelabelLinkUseCase:
    """La tool ``users`` por agente regular y el reetiquetado de vínculos de TODOS.

    Solo los regulares conversan y reciben la tool; el reetiquetador de cada uno usa SU
    memoria, SU historial y el ``DigestWriter`` que ya comparten la tool ``memory`` y la
    consolidación. Los sub-agentes no tienen conversaciones propias: no aportan
    reetiquetador.
    """
    relabelers: dict[str, IIdentityRelabeler] = {}
    fingerprint = _gateway_fingerprint(global_cfg)
    for agent_id, b in drafts.items():
        if registry.is_sub_agent(agent_id):
            continue
        try:
            relabelers[agent_id] = build_relabeler(
                b.cfg, memory=b.memory, history=b.history, digest=b.digest
            )
            b.tools.register(
                build_users_tool(
                    harness.identity.manage,
                    sender=harness.router,
                    agent_id=agent_id,
                    server_fingerprint=fingerprint,
                )
            )
        except Exception as exc:
            raise ConfigError(
                f"Agente '{agent_id}': falló el wiring de identidad. La tool `users` y el "
                f"reetiquetado de sus conversaciones no funcionarían. Detalle: {exc}"
            ) from exc
    relabel = build_relabel_link(harness.identity, relabelers=relabelers)
    harness.late_relabeler.link(relabel)
    return relabel


# ---------------------------------------------------------------------------
# 4. Canales
# ---------------------------------------------------------------------------


def _log_disabled_channels(registry: AgentRegistry) -> None:
    """Deja rastro de cada canal configurado (o heredado) que un agente tiene apagado: un bot
    mudo por un ``enabled`` que falta tiene que verse en el log de arranque."""
    for cfg in registry.list_regular():
        for name, block in cfg.channels.items():
            if hasattr(block, "enabled") and not cfg.is_channel_active(name):
                startup_event(
                    logger,
                    name,
                    status="skip",
                    agent=cfg.id,
                    reason=f"channels.{name}.enabled no es true",
                )


def _build_channels(
    registry: AgentRegistry,
    drafts: dict[str, _Draft],
    registries: _Registries,
    reloader: DaemonReloader,
    identity_gate: IIdentityGate,
) -> list[IChannel]:
    """Un ``IChannel`` por agente regular con Telegram activo. Un bot que no se puede
    construir se reporta como ``startup.resource`` con ``status=error`` y no
    tumba al daemon."""
    channels: list[IChannel] = []
    for agent_cfg in registry.list_regular():
        if active_telegram_config(agent_cfg) is None:
            continue
        b = drafts.get(agent_cfg.id)
        if b is None:
            continue
        try:
            bot, channel = build_channel(
                agent_cfg,
                build_telegram_bot_ports(_BotSource(b), identity_gate),
                b.telegram,
                reloader=reloader,
            )
        except ValueError as exc:
            startup_event(
                logger, "telegram_bot", status="error", agent=agent_cfg.id, reason=str(exc)
            )
            continue
        registries.bots[agent_cfg.id] = bot
        channels.append(channel)
    return channels


def _build_global_channels(
    global_config: GlobalConfig,
    registry: AgentRegistry,
    registries: _Registries,
    identity_gate: IIdentityGate,
    reloader: DaemonReloader,
    avatars: IAgentAvatars,
) -> list[IChannel]:
    """Un ``IChannel`` por canal global, construido UNA vez por proceso. Un canal
    que ningún agente tiene activo no se construye; uno que no se puede construir se
    reporta como ``startup.resource`` con ``status=error`` y no tumba al daemon."""
    channels: list[IChannel] = []
    for channel_name in _GLOBAL_CHANNELS:
        agents = {
            cfg.id: registries.agents[cfg.id]
            for cfg in registry.list_regular()
            if cfg.is_channel_active(channel_name.name) and cfg.id in registries.agents
        }
        if not agents:
            startup_event(
                logger,
                channel_name.name,
                status="skip",
                reason=f"ningún agente tiene channels.{channel_name.name}.enabled: true",
            )
            continue
        registered = registered_channel(channel_name.name)
        if registered is None or registered.global_model is None:
            raise ConfigError(
                f"Canal global '{channel_name.name}': no registró un modelo_global. "
                f"Los agentes {sorted(agents)} lo tienen activo pero no habría dónde leer "
                f"su listener (listeners.{channel_name.name})."
            )
        try:
            listener = global_config.listener(channel_name.name, registered.global_model)
            if listener is None:
                listener = registered.global_model()
            channel = channel_name.build(listener, agents, identity_gate, reloader, avatars)
        except ValueError as exc:
            startup_event(logger, channel_name.name, status="error", reason=str(exc))
            continue
        registries.links[channel_name.name] = channel
        channels.append(channel)
    return channels


class _BotSource:
    """Vista de un borrador con los nombres que ``build_telegram_bot_ports`` lee
    (los mismos del ``AgentRuntime``)."""

    def __init__(self, b: _Draft) -> None:
        self.run_agent = b.run_agent
        self.history = b.conversation
        self.scope_registry = b.scope_registry
        self.consolidate_memory = b.jobs.consolidate
        self.reconcile_memory = b.jobs.reconcile
        self.schedule_task = b.scheduler[0].use_case if b.scheduler else None
        self.manual_task_runner: IManualTaskRunner | None = (
            b.scheduler[0].service if b.scheduler else None
        )
        self.process_photo = b.process_photo
        self.transcribe_audio = b.transcribe_audio
        self.telegram_file_repo = b.telegram_file_repo
        self.telegram_file_downloader = b.telegram_file_downloader
        self.channel_outbound_registry = b.outbounds
        self.tools: IToolExecutor = b.tools


# ---------------------------------------------------------------------------
# 5. Ensamblar
# ---------------------------------------------------------------------------


def _freeze(b: _Draft) -> AgentRuntime:
    return AgentRuntime(
        agent_config=b.cfg,
        run_agent=b.run_agent,
        run_agent_one_shot=b.run_agent_one_shot,
        scope_registry=b.scope_registry,
        tracer=b.tracer,
        llm=b.llm,
        embedder=b.embedder,
        memory=b.memory,
        history_store=b.history,
        history=b.conversation,
        skills=b.skills,
        tools=b.tools,
        knowledge=b.knowledge,
        consolidate_memory=b.jobs.consolidate,
        reconcile_memory=b.jobs.reconcile,
        transcribe_audio=b.transcribe_audio,
        channel_outbound_registry=b.outbounds,
        schedule_task=b.scheduler[0].use_case if b.scheduler else None,
        manual_task_runner=b.scheduler[0].service if b.scheduler else None,
        process_photo=b.process_photo,
        broadcast_egress=b.telegram.egress if b.telegram else None,
        broadcast_adapter=b.telegram.broadcast if b.telegram else None,
        group_rate_limit=b.telegram.rate_limit if b.telegram else None,
        telegram_file_repo=b.telegram_file_repo,
        telegram_file_downloader=b.telegram_file_downloader,
    )
