"""Tests del wiring de ReconcileMemoryUseCase en container.py.

Cubre:
1. build_memory_settings propaga los campos de reconciliación desde MemoriesConfig.
2. AgentContainer construye ReconcileMemoryUseCase cuando reconciliation.enabled=True.
3. AgentContainer NO construye ReconcileMemoryUseCase cuando reconciliation.enabled=False.
4. La reconciliación es INDEPENDIENTE de la consolidación: se construye con
   reconciliation.enabled=True aunque consolidation.enabled=False.
5. build_reconcile_memory_task genera el nombre correcto, TriggerType, schedule y task_id.
6. ReconcileDispatchAdapter llama al use case correcto por agent_id.
7. ReconcileDispatchAdapter lanza ValueError cuando el agent_id no existe.
8. _wire_memory_sub_agents llama a set_reconciler cuando reconciliation.agent_id apunta
   a un sub-agente válido (happy path).
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from inaki.scheduler.adapters.builtin_tasks import (
    _RECONCILE_MEMORY_BASE_ID,
    build_reconcile_memory_task,
)
from inaki.scheduler.adapters.dispatch import ReconcileDispatchAdapter
from inaki.scheduler.domain.task import TriggerType
from inaki.kernel.domain.agent_settings import MemorySettings
from inaki.config import (
    AgentConfig,
    AgentDelegationConfig,
    CaptureConfig,
    ChatHistoryConfig,
    ConsolidationConfig,
    DelegationConfig,
    EmbeddingConfig,
    GlobalConfig,
    LLMConfig,
    MemoriesConfig,
    ProviderConfig,
    ReconciliationConfig,
)
from inaki.memory.tools.memory_tool import MemoryTool
from inaki.memory.tools.search_history_tool import SearchHistoryTool
from inaki.memory.tools.tool_output_tool import ToolOutputTool
from inaki.memory.use_cases.digest import DigestWriter
from inaki.shared.identity import IdentityScope
from inaki.kernel.ports.identity_port import IIdentityRelabeler
from inaki.memory.use_cases.reconcile_memory import ReconcileMemoryUseCase
from inaki.memory.wiring import (
    MemoryJobs,
    MemorySubAgent,
    build_memory_jobs,
    build_memory_settings,
    build_memory_tools,
    build_relabeler,
    wire_memory_sub_agents,
)

# ---------------------------------------------------------------------------
# Helpers — idéntico patrón que test_container_wire_scheduler.py
# ---------------------------------------------------------------------------


class FakeEmbedder:
    async def embed_passage(self, text: str) -> list[float]:
        return [1.0, 0.0, 0.0]

    async def embed_query(self, text: str) -> list[float]:
        return [1.0, 0.0, 0.0]


def _make_memory_config(
    enabled: bool = True,
    reconcile_enabled: bool = False,
    reconcile_schedule: str = "0 4 * * 1",
    reconcile_similarity_threshold: float = 0.80,
    reconcile_top_k: int = 10,
    reconcile_agent_id: str | None = None,
) -> MemoriesConfig:
    """Construye un MemoriesConfig mapeando los params legacy a las sub-secciones.

    ``enabled`` controla la consolidación; los ``reconcile_*`` controlan la
    reconciliación (sección independiente). El sub-agente reconciliador se declara
    en ``reconciliation.agent_id`` (antes vivía en ``reconcile_llm.agent_id``).
    """
    return MemoriesConfig(
        db_filename=":memory:",
        consolidation=ConsolidationConfig(enabled=enabled),
        reconciliation=ReconciliationConfig(
            enabled=reconcile_enabled,
            schedule=reconcile_schedule,
            similarity_threshold=reconcile_similarity_threshold,
            top_k=reconcile_top_k,
            agent_id=reconcile_agent_id,
        ),
    )


def _make_agent_config(
    agent_id: str = "test-agent",
    memory_cfg: MemoriesConfig | None = None,
) -> AgentConfig:
    return AgentConfig(
        id=agent_id,
        name=agent_id.capitalize(),
        description=f"Agent {agent_id}",
        system_prompt="Test prompt",
        llm=LLMConfig(provider="openrouter", model="test-model"),
        embedding=EmbeddingConfig(provider="e5_onnx", model_dirname="models/test"),
        memories=memory_cfg or _make_memory_config(),
        chat_history=ChatHistoryConfig(db_filename="/tmp/inaki_test/history.db"),
        delegation=AgentDelegationConfig(enabled=False),
        providers={"openrouter": ProviderConfig(api_key="test-key")},
    )


def _make_global_config() -> GlobalConfig:
    from inaki.config import (
        AppConfig,
        SchedulerConfig,
        SkillsConfig,
        ToolsConfig,
        WorkspaceConfig,
    )

    return GlobalConfig(
        app=AppConfig(ext_dirs=[]),
        llm=LLMConfig(provider="openrouter", model="test-model"),
        embedding=EmbeddingConfig(provider="e5_onnx", model_dirname="models/test"),
        memories=MemoriesConfig(db_filename=":memory:"),
        chat_history=ChatHistoryConfig(db_filename="/tmp/inaki_test/history.db"),
        skills=SkillsConfig(),
        tools=ToolsConfig(),
        scheduler=SchedulerConfig(),
        workspace=WorkspaceConfig(),
        delegation=DelegationConfig(),
        providers={"openrouter": ProviderConfig(api_key="test-key")},
    )


# ---------------------------------------------------------------------------
# 1. build_memory_settings propaga los campos de reconciliación
# ---------------------------------------------------------------------------


def test_build_memory_settings_propagates_reconcile_fields() -> None:
    """Los campos de reconciliación del MemoriesConfig deben aparecer en MemorySettings.

    El VO ``MemorySettings.reconciliation`` solo lleva ``similarity_threshold`` y
    ``top_k``; ``enabled``/``schedule``/``agent_id`` son del wiring (no del VO).
    """
    mem_cfg = _make_memory_config(
        reconcile_enabled=True,
        reconcile_schedule="0 2 * * 0",
        reconcile_similarity_threshold=0.75,
        reconcile_top_k=15,
    )

    settings = build_memory_settings(mem_cfg)

    assert isinstance(settings, MemorySettings)
    assert settings.reconciliation.similarity_threshold == 0.75
    assert settings.reconciliation.top_k == 15


def test_build_memory_settings_defaults_reconcile() -> None:
    """Con MemoriesConfig defaults, MemorySettings usa los valores por defecto de reconcile."""
    mem_cfg = MemoriesConfig(db_filename=":memory:")

    settings = build_memory_settings(mem_cfg)

    assert settings.reconciliation.similarity_threshold == 0.80
    assert settings.reconciliation.top_k == 10


def test_build_memory_settings_propagates_capture_fields() -> None:
    """Los campos de ``memories.capture`` deben aparecer en ``MemorySettings.capture``."""
    mem_cfg = MemoriesConfig(
        db_filename=":memory:",
        capture=CaptureConfig(enabled=False, dedup_similarity=0.65),
    )

    settings = build_memory_settings(mem_cfg)

    assert settings.capture.enabled is False
    assert settings.capture.dedup_similarity == 0.65


def test_build_memory_settings_defaults_capture() -> None:
    """Con MemoriesConfig defaults, MemorySettings usa los valores por defecto de capture."""
    mem_cfg = MemoriesConfig(db_filename=":memory:")

    settings = build_memory_settings(mem_cfg)

    assert settings.capture.enabled is True
    assert settings.capture.dedup_similarity == 0.80


# ---------------------------------------------------------------------------
# 2. AgentContainer construye ReconcileMemoryUseCase cuando habilitado
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 3. AgentContainer NO construye ReconcileMemoryUseCase cuando reconciliation.enabled=False
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 4. La reconciliación es INDEPENDIENTE de la consolidación
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 5. build_reconcile_memory_task: nombre, TriggerType, schedule y task_id correctos
# ---------------------------------------------------------------------------


def test_build_reconcile_memory_task_properties() -> None:
    """La builtin task tiene las propiedades esperadas."""
    schedule = "0 4 * * 1"
    agent_id = "mi_agente"
    task_id = _RECONCILE_MEMORY_BASE_ID

    task = build_reconcile_memory_task(schedule, agent_id, task_id)

    assert task.name == f"reconcile_memory_{agent_id}"
    assert task.trigger_type == TriggerType.RECONCILE_MEMORY
    assert task.schedule == schedule
    assert task.id == task_id
    assert task.trigger_payload.agent_id == agent_id  # type: ignore[union-attr]
    assert task.executions_remaining is None  # recurrente sin límite


def test_build_reconcile_memory_task_id_base_is_10() -> None:
    """El ID base de reconciliación debe ser 10 (evita colisión con user tasks en 100)."""
    assert _RECONCILE_MEMORY_BASE_ID == 10


def test_build_reconcile_memory_task_ids_differ_per_agent() -> None:
    """Dos agentes distintos reciben IDs de task distintos."""
    t1 = build_reconcile_memory_task("0 4 * * 1", "agente_a", _RECONCILE_MEMORY_BASE_ID)
    t2 = build_reconcile_memory_task("0 4 * * 1", "agente_b", _RECONCILE_MEMORY_BASE_ID + 1)

    assert t1.id != t2.id
    assert t1.name != t2.name


def test_build_reconcile_memory_task_configured_schedule() -> None:
    """El schedule que se pasa es el que aparece en la tarea (no un hardcoded)."""
    schedule_custom = "30 2 * * 5"  # viernes 2:30am
    task = build_reconcile_memory_task(schedule_custom, "agente", 10)

    assert task.schedule == schedule_custom


# ---------------------------------------------------------------------------
# 6. ReconcileDispatchAdapter llama al use case correcto por agent_id
# ---------------------------------------------------------------------------


async def test_reconcile_dispatch_adapter_llama_use_case() -> None:
    """ReconcileDispatchAdapter.reconcile invoca el use case del agente correcto."""
    mock_uc = MagicMock(spec=ReconcileMemoryUseCase)
    mock_uc.execute = AsyncMock(return_value="Reconciliación completada: 1 cluster(s).")

    adapter = ReconcileDispatchAdapter({"agente_x": mock_uc})

    result = await adapter.reconcile("agente_x")

    mock_uc.execute.assert_awaited_once()
    assert "Reconciliación" in result


# ---------------------------------------------------------------------------
# 7. ReconcileDispatchAdapter lanza ValueError cuando agent_id no existe
# ---------------------------------------------------------------------------


async def test_reconcile_dispatch_adapter_raises_for_nonexistent_agent_id() -> None:
    """Si el agent_id no tiene use case, ReconcileDispatchAdapter lanza ValueError."""
    adapter = ReconcileDispatchAdapter({})

    with pytest.raises(ValueError, match="agente_inexistente"):
        await adapter.reconcile("agente_inexistente")


# ---------------------------------------------------------------------------
# 8. _wire_memory_sub_agents llama a set_reconciler con sub-agente válido
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# build_memory_jobs — cada job se construye solo si SU flag está habilitado
# ---------------------------------------------------------------------------


def _jobs(mem_cfg: MemoriesConfig) -> MemoryJobs:
    memory = MagicMock()
    digest = DigestWriter(memory, agent_id="test-agent", settings=build_memory_settings(mem_cfg))
    return build_memory_jobs(
        _make_agent_config(memory_cfg=mem_cfg),
        base_llm=AsyncMock(),
        memory=memory,
        embedder=FakeEmbedder(),
        history=AsyncMock(),
        digest=digest,
    )


def test_reconcile_built_when_enabled() -> None:
    jobs = _jobs(_make_memory_config(enabled=True, reconcile_enabled=True))
    assert isinstance(jobs.reconcile, ReconcileMemoryUseCase)
    assert jobs.consolidate is not None


def test_reconcile_not_built_when_disabled() -> None:
    jobs = _jobs(_make_memory_config(enabled=True, reconcile_enabled=False))
    assert jobs.reconcile is None and jobs.consolidate is not None


def test_reconcile_built_even_if_consolidation_is_off() -> None:
    """La reconciliación dejó de depender de la consolidación: alcanza con
    ``reconciliation.enabled=True`` para reconciliar recuerdos preexistentes."""
    jobs = _jobs(_make_memory_config(enabled=False, reconcile_enabled=True))
    assert jobs.reconcile is not None and jobs.consolidate is None


# ---------------------------------------------------------------------------
# wire_sub_agentes_de_memoria — el reconciliador sub-agente llega por set_reconciler
# ---------------------------------------------------------------------------


def test_wire_sub_agents_calls_set_reconciler_with_valid_sub_agent() -> None:
    mem_cfg = _make_memory_config(
        enabled=True, reconcile_enabled=True, reconcile_agent_id="memory_reconciler"
    )
    mock_uc = MagicMock(spec=ReconcileMemoryUseCase)
    mock_uc.set_reconciler = MagicMock()
    sub = MemorySubAgent(one_shot=MagicMock(), system_prompt="Test prompt")

    wire_memory_sub_agents(
        "agente_principal",
        MemoryJobs(consolidate=None, reconcile=mock_uc),
        mem_cfg,
        agents={"memory_reconciler": sub},
        is_sub_agent=lambda aid: aid == "memory_reconciler",
        max_iterations=10,
        timeout_seconds=60,
    )

    # El sub declara system_prompt="Test prompt" → se pasa como override.
    mock_uc.set_reconciler.assert_called_once_with(
        sub.one_shot, system_prompt_override="Test prompt", max_iterations=10, timeout_seconds=60
    )


def test_wire_sub_agents_logs_error_if_id_is_not_a_sub_agent(caplog) -> None:
    mem_cfg = _make_memory_config(
        enabled=True, reconcile_enabled=True, reconcile_agent_id="regular"
    )
    mock_uc = MagicMock(spec=ReconcileMemoryUseCase)
    mock_uc.set_reconciler = MagicMock()

    with caplog.at_level("ERROR"):
        wire_memory_sub_agents(
            "agente_principal",
            MemoryJobs(consolidate=None, reconcile=mock_uc),
            mem_cfg,
            agents={"regular": MemorySubAgent(one_shot=MagicMock(), system_prompt="")},
            is_sub_agent=lambda aid: False,
            max_iterations=10,
            timeout_seconds=60,
        )

    mock_uc.set_reconciler.assert_not_called()
    assert "debe apuntar a un sub-agente" in caplog.text


# ---------------------------------------------------------------------------
# build_memory_tools — tool única `memory` + `search_history` + `tool_output`
# ---------------------------------------------------------------------------


def test_build_memory_tools_returns_memory_search_history_and_tool_output() -> None:
    """La tríada vieja (search_memory/delete_memory/update_memory) desapareció:
    ``build_memory_tools`` devuelve exactamente ``memory`` (tool única) y
    ``search_history`` (sin cambios), más ``tool_output`` (lectura del output
    completo de un tool result truncado)."""
    memory = MagicMock()
    digest = DigestWriter(
        memory, agent_id="test-agent", settings=build_memory_settings(_make_memory_config())
    )

    tools = build_memory_tools(
        _make_agent_config(),
        memory=memory,
        embedder=FakeEmbedder(),
        history=AsyncMock(),
        get_identity=lambda: None,
        digest=digest,
    )

    assert [t.name for t in tools] == ["memory", "search_history", "tool_output"]
    assert isinstance(tools[0], MemoryTool)
    assert isinstance(tools[1], SearchHistoryTool)
    assert isinstance(tools[2], ToolOutputTool)


def test_build_relabeler_builds_use_case_with_agent_digest() -> None:
    memory = MagicMock()
    digest = DigestWriter(
        memory, agent_id="test-agent", settings=build_memory_settings(_make_memory_config())
    )

    uc = build_relabeler(_make_agent_config(), memory=memory, history=AsyncMock(), digest=digest)

    assert isinstance(uc, IIdentityRelabeler)


# ---------------------------------------------------------------------------
# build_memory_jobs — el DigestWriter que recibe es el MISMO que consume el
# consolidador (compartido con la tool `memory`)
# ---------------------------------------------------------------------------


def test_build_memory_jobs_shares_digest_instance_with_caller() -> None:
    """El ``digest`` pasado a ``build_memory_jobs`` debe ser el que usa
    ``ConsolidateMemoryUseCase`` internamente — identidad, no una copia — para
    que consolidación y captura en vivo rendericen siempre el mismo archivo."""
    memory = MagicMock()
    mem_cfg = _make_memory_config(enabled=True)
    digest = DigestWriter(memory, agent_id="test-agent", settings=build_memory_settings(mem_cfg))

    jobs = build_memory_jobs(
        _make_agent_config(memory_cfg=mem_cfg),
        base_llm=AsyncMock(),
        memory=memory,
        embedder=FakeEmbedder(),
        history=AsyncMock(),
        digest=digest,
    )

    assert jobs.consolidate is not None
    assert jobs.consolidate._digest is digest


def test_build_memory_settings_carries_the_agent_folder(tmp_path) -> None:
    mem_cfg = _make_memory_config(enabled=True)

    settings = build_memory_settings(mem_cfg, agent_dir=str(tmp_path))

    assert settings.agent_dir == str(tmp_path)
    assert settings.digest_file(IdentityScope("user", "alberto")) == (
        tmp_path / "people" / "alberto" / "digest.md"
    )
    # Sin carpeta (sub-agente) no hay digest.
    assert build_memory_settings(mem_cfg).digest_file(IdentityScope("user", "alberto")) is None


def test_build_digest_writer_uses_the_agent_folder(tmp_path) -> None:
    from inaki.memory.wiring import build_digest_writer

    cfg = _make_agent_config(agent_id="agente-x")

    writer = build_digest_writer(cfg, AsyncMock(), agent_dir=str(tmp_path))

    assert writer.settings.agent_dir == str(tmp_path)
    assert writer.settings.digest_file(IdentityScope("telegram", "1")) == (
        tmp_path / "groups" / "telegram" / "1" / "digest.md"
    )


def test_build_digest_writer_does_not_warn_without_agent_id_placeholder(caplog, tmp_path) -> None:
    """Ya no hay template: el wiring no emite el WARNING del ``{agent_id}`` ausente."""
    import logging

    from inaki.memory.wiring import build_digest_writer

    with caplog.at_level(logging.WARNING):
        build_digest_writer(
            _make_agent_config(agent_id="agente-x"), AsyncMock(), agent_dir=str(tmp_path)
        )

    assert not [r for r in caplog.records if r.levelno == logging.WARNING]
