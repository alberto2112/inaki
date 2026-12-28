"""Wiring del módulo memory: config → adapters, use cases y tools de memoria.

Único fichero del módulo con permiso para importar ``inaki.config`` (declarado
en su contrato de ``import-linter``): acá se traduce el schema user-facing a lo
que cada pieza del módulo consume. El composition root llama a estas funciones
y no sabe cómo se arma un repo de memoria ni cuándo un LLM de memorias se
comparte con el del agente.
"""

from __future__ import annotations

import logging
from pathlib import Path
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from functools import cache

from inaki.config import AgentConfig, MemoriesConfig
from inaki.kernel.domain.agent_settings import (
    CaptureSettings,
    ConsolidationSettings,
    MemorySettings,
    ReconciliationSettings,
)
from inaki.kernel.ports.embedding_port import IEmbeddingProvider
from inaki.kernel.ports.history_port import IHistoryStore
from inaki.kernel.ports.llm_port import ILLMProvider
from inaki.kernel.ports.memory_port import IMemoryRepository
from inaki.kernel.ports.tool_port import ITool
from inaki.kernel.run_agent_one_shot import RunAgentOneShotUseCase
from inaki.llm.wiring import LLMProviderFactory
from inaki.memory.adapters.sqlite_history_store import HistoryStoreSettings, SQLiteHistoryStore
from inaki.memory.adapters.sqlite_memory_repo import SQLiteMemoryRepository
from inaki.memory.memory_admin import AgentMemories, MemoryAdmin
from inaki.memory.tools.memory_tool import MemoryTool
from inaki.memory.tools.search_history_tool import SearchHistoryTool
from inaki.memory.tools.tool_output_tool import ToolOutputTool
from inaki.memory.use_cases.consolidate_all_agents import ConsolidateAllAgentsUseCase
from inaki.memory.use_cases.consolidate_memory import ConsolidateMemoryUseCase
from inaki.memory.use_cases.digest import DigestWriter
from inaki.memory.use_cases.reconcile_memory import ReconcileMemoryUseCase
from inaki.memory.use_cases.regenerate_digests import RegenerateMissingDigests
from inaki.memory.use_cases.relabel_identity import RelabelIdentityUseCase
from inaki.shared.identity import IdentityScope

logger = logging.getLogger(__name__)


def build_memory_settings(
    memories_cfg: MemoriesConfig, *, agent_dir: str | Path = ""
) -> MemorySettings:
    """Mapea el bloque ``memories`` → VO del kernel (lo consume el turno y la consolidación).

    ``agent_dir`` (la carpeta del agente) no está en la config: lo pasa el ensamblador.
    Sin ella no hay digest ni memoria caliente (sub-agentes, jobs que no los usan)."""
    cons = memories_cfg.consolidation
    rec = memories_cfg.reconciliation
    cap = memories_cfg.capture
    return MemorySettings(
        agent_dir=str(agent_dir) if agent_dir else "",
        digest_size=memories_cfg.digest_size,
        consolidation=ConsolidationSettings(
            min_relevance_score=cons.min_relevance_score,
            keep_last_messages=cons.keep_last_messages,
            channels_infused=(tuple(cons.channels_infused) if cons.channels_infused else None),
        ),
        reconciliation=ReconciliationSettings(
            similarity_threshold=rec.similarity_threshold,
            top_k=rec.top_k,
        ),
        capture=CaptureSettings(
            enabled=cap.enabled,
            dedup_similarity=cap.dedup_similarity,
        ),
    )


def build_memory_repo(cfg: AgentConfig, embedder: IEmbeddingProvider) -> IMemoryRepository:
    return SQLiteMemoryRepository(cfg.memories.db_filename, embedder)


def build_history_store(cfg: AgentConfig) -> SQLiteHistoryStore:
    return SQLiteHistoryStore(
        HistoryStoreSettings(
            db_filename=cfg.chat_history.db_filename,
            max_messages=cfg.chat_history.max_messages,
        )
    )


def build_digest_writer(
    cfg: AgentConfig, memory: IMemoryRepository, *, agent_dir: str | Path
) -> DigestWriter:
    """El renderer ÚNICO del digest markdown, compartido por la tool ``memory``
    (``create``/``update``/``delete`` en vivo), ``ConsolidateMemoryUseCase`` (extracción
    nocturna), el regenerador de arranque y el reetiquetado — mismo formato, mismo
    fichero por entidad, dentro de la carpeta del agente (``agent_dir``)."""
    return DigestWriter(
        memory,
        agent_id=cfg.id,
        settings=build_memory_settings(cfg.memories, agent_dir=agent_dir),
    )


def build_memory_admin(
    agents: Iterable[AgentConfig],
    *,
    agent_dir: Callable[[str], Path | None],
    create_embedder: Callable[[AgentConfig], IEmbeddingProvider],
) -> MemoryAdmin:
    """La vista de operador de los recuerdos, sin levantar los agentes (``inaki memory``).

    Una base que no existe se saltea: consultar no puede crearla. ``create_embedder`` se
    llama una vez por config de embeddings distinta, y solo si hay una búsqueda."""
    repos: dict[str, SQLiteMemoryRepository] = {}
    embedders: list[tuple[AgentConfig, Callable[[], IEmbeddingProvider]]] = []

    def _embedder(cfg: AgentConfig) -> Callable[[], IEmbeddingProvider]:
        for other, known in embedders:
            if other.embedding == cfg.embedding and other.providers == cfg.providers:
                return known
        embedders.append((cfg, cache(lambda: create_embedder(cfg))))
        return embedders[-1][1]

    found = []
    for cfg in agents:
        path = cfg.memories.db_filename
        if not Path(path).is_file():
            continue
        repo = repos.setdefault(path, SQLiteMemoryRepository(path))
        digest = build_digest_writer(cfg, repo, agent_dir=agent_dir(cfg.id) or "")
        found.append(AgentMemories(cfg.id, repo, digest, _embedder(cfg)))
    return MemoryAdmin(found)


def build_digest_regenerator(
    cfg: AgentConfig, *, memory: IMemoryRepository, digest: DigestWriter
) -> RegenerateMissingDigests:
    """El regenerador de arranque de los digests por agente (``digest`` = el del agente,
    que ya sabe dónde vive cada digest)."""
    return RegenerateMissingDigests(
        memory=memory,
        digest=digest,
        settings=digest.settings,
        agent_id=cfg.id,
    )


def build_relabeler(
    cfg: AgentConfig,
    *,
    memory: IMemoryRepository,
    history: IHistoryStore,
    digest: DigestWriter,
) -> RelabelIdentityUseCase:
    """El reetiquetador de identidad de UN agente (``IIdentityRelabeler``).

    ``digest`` es la misma instancia que usan la tool ``memory`` y la consolidación,
    así el digest regenerado al reetiquetar tiene el formato y la ruta del turno."""
    return RelabelIdentityUseCase(
        history=history,
        memory=memory,
        digest=digest,
        settings=digest.settings,
    )


def resolve_memories_llm(cfg: AgentConfig, base_llm: ILLMProvider) -> ILLMProvider:
    """El ``ILLMProvider`` COMPARTIDO por consolidación y reconciliación (``memories.llm``).

    Si ``memories.llm`` no existe o su config efectiva es idéntica a ``cfg.llm``,
    REUSA ``base_llm`` (no duplica clientes HTTP). Si difiere, instancia un
    provider nuevo por la MISMA factory que el LLM del agente
    (``LLMProviderFactory.create``), así que una entrada con ``type`` explícito
    sirve igual acá que en ``llm``.
    La customización POR JOB no pasa por acá: la aporta el sub-agente de cada
    sección (``consolidation.agent_id`` / ``reconciliation.agent_id``) vía
    :func:`wire_memory_sub_agents`. Puede lanzar ``ConfigError`` si el
    provider del override requiere creds y no existe entrada en el registry.
    """
    merged = cfg.memories.merged_llm_config(cfg.llm)
    if merged == cfg.llm:
        return base_llm
    logger.info(
        "Agente '%s': LLM de memoria dedicado (compartido por ambos jobs) — "
        "provider=%s, model=%s, reasoning_effort=%s, max_tokens=%d",
        cfg.id,
        merged.provider,
        merged.model,
        merged.reasoning_effort,
        merged.max_tokens,
    )
    return LLMProviderFactory.create(merged, cfg.providers)


@dataclass(frozen=True)
class MemoryJobs:
    """Los dos jobs de memoria de un agente; ``None`` el que su config no habilita."""

    consolidate: ConsolidateMemoryUseCase | None
    reconcile: ReconcileMemoryUseCase | None


def build_memory_jobs(
    cfg: AgentConfig,
    *,
    base_llm: ILLMProvider,
    memory: IMemoryRepository,
    embedder: IEmbeddingProvider,
    history: IHistoryStore,
    digest: DigestWriter,
) -> MemoryJobs:
    """``digest`` es la MISMA instancia que usa la tool ``memory`` (ver
    :func:`build_digest_writer`): consolidación nocturna y captura en vivo
    comparten un solo renderer, así el digest que ve el turno siempre refleja
    ambas fuentes sin regenerarlo dos veces con formatos distintos."""
    cons_enabled = cfg.memories.consolidation.enabled
    rec_enabled = cfg.memories.reconciliation.enabled
    if not (cons_enabled or rec_enabled):
        return MemoryJobs(consolidate=None, reconcile=None)
    llm = resolve_memories_llm(cfg, base_llm)
    settings = build_memory_settings(cfg.memories)
    consolidate = (
        ConsolidateMemoryUseCase(
            llm=llm,
            memory=memory,
            embedder=embedder,
            history=history,
            agent_id=cfg.id,
            memory_config=settings,
            delay_seconds=cfg.memories.consolidation.delay_seconds,
            digest=digest,
        )
        if cons_enabled
        else None
    )
    reconcile = (
        ReconcileMemoryUseCase(
            llm=llm,
            memory=memory,
            embedder=embedder,
            agent_id=cfg.id,
            memory_config=settings,
        )
        if rec_enabled
        else None
    )
    return MemoryJobs(consolidate=consolidate, reconcile=reconcile)


def build_memory_tools(
    cfg: AgentConfig,
    *,
    memory: IMemoryRepository,
    embedder: IEmbeddingProvider,
    history: IHistoryStore,
    get_identity: Callable[[], IdentityScope | None],
    digest: DigestWriter,
) -> list[ITool]:
    """Gestión de recuerdos (tool única ``memory``: search/list/update/delete, y
    ``create`` si ``memories.capture.enabled``) y búsqueda en el historial CRUDO
    scopeada al ``agent_id`` (``search_history``, sin cambios), más la lectura del
    output completo de un tool result truncado (``tool_output``)."""
    capture = build_memory_settings(cfg.memories).capture
    return [
        MemoryTool(
            memory=memory,
            embedder=embedder,
            agent_id=cfg.id,
            get_identity=get_identity,
            digest=digest,
            capture=capture,
        ),
        SearchHistoryTool(history=history, agent_id=cfg.id),
        ToolOutputTool(history=history, agent_id=cfg.id),
    ]


def build_consolidate_all(
    consolidators: Mapping[str, ConsolidateMemoryUseCase], *, delay_seconds: int
) -> ConsolidateAllAgentsUseCase:
    return ConsolidateAllAgentsUseCase(
        enabled_agents=dict(consolidators), delay_seconds=delay_seconds
    )


@dataclass(frozen=True)
class MemorySubAgent:
    """Lo que un job de memoria necesita de un sub-agente resuelto: su one-shot y su prompt."""

    one_shot: RunAgentOneShotUseCase
    system_prompt: str


def wire_memory_sub_agents(
    agent_id: str,
    jobs: MemoryJobs,
    memories_cfg: MemoriesConfig,
    *,
    agents: Mapping[str, MemorySubAgent],
    is_sub_agent: Callable[[str], bool],
    max_iterations: int,
    timeout_seconds: int,
) -> None:
    """Conecta el extractor (consolidación) y el reconciliador (reconciliación) sub-agente.

    Cada sección puede nombrar un ``agent_id``; si no existe o no es un
    sub-agente se loguea ``ERROR`` y el job sigue con su prompt por defecto
    (graceful: la memoria no se apaga por un id mal escrito).
    """
    if jobs.consolidate is not None:
        sub = _resolve_sub_agent(
            agent_id,
            memories_cfg.consolidation.agent_id,
            "consolidation",
            "consolidación usará el prompt extractor por defecto",
            agents=agents,
            is_sub_agent=is_sub_agent,
        )
        if sub is not None:
            jobs.consolidate.set_extractor(
                sub.one_shot,
                system_prompt_override=sub.system_prompt if sub.system_prompt.strip() else None,
                max_iterations=max_iterations,
                timeout_seconds=timeout_seconds,
            )
            logger.info(
                "Agente '%s': memory extractor wired → sub-agente '%s'",
                agent_id,
                memories_cfg.consolidation.agent_id,
            )
    if jobs.reconcile is not None:
        sub = _resolve_sub_agent(
            agent_id,
            memories_cfg.reconciliation.agent_id,
            "reconciliation",
            "reconciliación usará el prompt hardcodeado + LLM del agente",
            agents=agents,
            is_sub_agent=is_sub_agent,
        )
        if sub is not None:
            jobs.reconcile.set_reconciler(
                sub.one_shot,
                system_prompt_override=sub.system_prompt if sub.system_prompt.strip() else None,
                max_iterations=max_iterations,
                timeout_seconds=timeout_seconds,
            )
            logger.info(
                "Agente '%s': memory reconciler wired → sub-agente '%s'",
                agent_id,
                memories_cfg.reconciliation.agent_id,
            )


def _resolve_sub_agent(
    agent_id: str,
    target_id: str | None,
    section: str,
    consequence: str,
    *,
    agents: Mapping[str, MemorySubAgent],
    is_sub_agent: Callable[[str], bool],
) -> MemorySubAgent | None:
    if not target_id:
        return None
    sub = agents.get(target_id)
    if sub is None:
        logger.error(
            "Agente '%s': memories.%s.agent_id='%s' no existe — %s",
            agent_id,
            section,
            target_id,
            consequence,
        )
        return None
    if not is_sub_agent(target_id):
        logger.error(
            "Agente '%s': memories.%s.agent_id='%s' debe apuntar a un sub-agente "
            "(en agents/sub/), no a un agente regular — %s",
            agent_id,
            section,
            target_id,
            consequence,
        )
        return None
    return sub
