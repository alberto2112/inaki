"""Tests para `AgentRegistry` con `agents_dir` explícito."""

from __future__ import annotations

from pathlib import Path

import pytest

from inaki.config import AgentRegistry
from inaki.shared.errors import ConfigError
from tests.agents_on_disk import agent_dir, write_agent

_GLOBAL_RAW: dict = {
    "llm": {"provider": "openrouter", "model": "anthropic/claude-3-5-haiku"},
    "embedding": {"provider": "e5_onnx", "model_dirname": "models/e5-small"},
    "memories": {"db_filename": "data/inaki.db"},
    "history": {"db_filename": "data/history.db"},
}


def _write_agent(
    agents_dir: Path, agent_id: str, name: str = "Test Agent", *, sub: bool = False
) -> None:
    write_agent(
        agents_dir,
        agent_id,
        {
            "name": name,
            "description": "un agente de prueba",
            "system_prompt": "soy un test",
        },
        sub=sub,
    )


def test_registry_uses_agents_dir_argument(tmp_path: Path) -> None:
    agents_dir = tmp_path / "custom_agents"
    _write_agent(agents_dir, "alpha", name="Alpha")

    registry = AgentRegistry(agents_dir, _GLOBAL_RAW)

    assert [a.id for a in registry.list_all()] == ["alpha"]
    assert registry.get("alpha").name == "Alpha"


def test_registry_does_not_look_under_config_subdir(tmp_path: Path) -> None:
    """Regresión: antes derivaba `agents_dir = config_dir / 'agents'`."""
    agents_dir = tmp_path / "agents"
    _write_agent(agents_dir, "alpha")

    wrong_dir = tmp_path / "config" / "agents"
    _write_agent(wrong_dir, "beta")

    registry = AgentRegistry(agents_dir, _GLOBAL_RAW)

    ids = {a.id for a in registry.list_all()}
    assert ids == {"alpha"}
    assert "beta" not in ids


def test_registry_empty_when_agents_dir_missing(tmp_path: Path) -> None:
    registry = AgentRegistry(tmp_path / "nonexistent", _GLOBAL_RAW)

    assert registry.list_all() == []


def _write_agent_with_channels(
    agents_dir: Path, agent_id: str, channels_block: str, *, sub: bool = False
) -> None:
    header = (
        f'name: "{agent_id}"\n'
        'description: "agente de prueba"\n'
        'system_prompt: "soy un test"\n'
        "channels:\n"
    )
    write_agent(agents_dir, agent_id, header + channels_block, sub=sub)


def test_registry_rejects_duplicate_telegram_token(tmp_path: Path) -> None:
    """Dos agentes con el mismo token Telegram levantarían pollings en conflicto."""
    agents_dir = tmp_path / "agents"
    block = '  telegram:\n    enabled: true\n    token: "SAME-TOKEN"\n'
    _write_agent_with_channels(agents_dir, "principal", block)
    _write_agent_with_channels(agents_dir, "secundario", block)

    with pytest.raises(ConfigError) as exc_info:
        AgentRegistry(agents_dir, _GLOBAL_RAW)

    msg = str(exc_info.value)
    assert "Telegram" in msg
    assert "principal" in msg and "secundario" in msg
    assert "delegate" in msg  # guía al shape correcto


def test_registry_allows_single_agent_with_telegram(tmp_path: Path) -> None:
    """Happy path: solo el agente principal declara channels.telegram."""
    agents_dir = tmp_path / "agents"
    _write_agent_with_channels(
        agents_dir, "principal", '  telegram:\n    enabled: true\n    token: "UNIQUE-TOKEN"\n'
    )
    _write_agent(agents_dir, "subagente")  # sin channels

    registry = AgentRegistry(agents_dir, _GLOBAL_RAW)

    assert {a.id for a in registry.list_all()} == {"principal", "subagente"}
    assert len(registry.agents_with_channel("telegram")) == 1


def test_sub_agents_loaded_from_sub_subdir(tmp_path: Path) -> None:
    """Sub-agentes en agents/sub/ se cargan y se distinguen de los regulares."""
    agents_dir = tmp_path / "agents"
    _write_agent(agents_dir, "principal")
    _write_agent(agents_dir, "worker", name="Worker", sub=True)

    registry = AgentRegistry(agents_dir, _GLOBAL_RAW)

    assert {a.id for a in registry.list_all()} == {"principal", "worker"}
    assert [a.id for a in registry.list_regular()] == ["principal"]
    assert [a.id for a in registry.list_sub_agents()] == ["worker"]
    assert not registry.is_sub_agent("principal")
    assert registry.is_sub_agent("worker")


def test_get_sub_agent_raw_returns_delta_without_global(tmp_path: Path) -> None:
    """get_sub_agent_raw devuelve el delta crudo del sub-agente, sin global_raw mezclado."""
    agents_dir = tmp_path / "agents"
    _write_agent(agents_dir, "worker", name="Worker", sub=True)

    registry = AgentRegistry(agents_dir, _GLOBAL_RAW)

    raw = registry.get_sub_agent_raw("worker")
    assert raw is not None
    assert raw["id"] == "worker"
    assert raw["name"] == "Worker"
    assert "llm" not in raw
    assert "memories" not in raw


def test_get_sub_agent_raw_unknown_id_returns_none(tmp_path: Path) -> None:
    agents_dir = tmp_path / "agents"
    _write_agent(agents_dir, "principal")

    registry = AgentRegistry(agents_dir, _GLOBAL_RAW)

    assert registry.get_sub_agent_raw("nope") is None
    assert registry.get_sub_agent_raw("principal") is None  # no es sub-agente


def test_sub_agents_excluded_from_agents_with_channel(tmp_path: Path) -> None:
    """Sub-agentes con channels declarados no aparecen en agents_with_channel."""
    agents_dir = tmp_path / "agents"
    _write_agent_with_channels(
        agents_dir, "principal", '  telegram:\n    enabled: true\n    token: "TOKEN-MAIN"\n'
    )
    # Sub-agente con channels: debe ser ignorado para canales
    _write_agent_with_channels(
        agents_dir,
        "worker",
        '  telegram:\n    enabled: true\n    token: "TOKEN-WORKER"\n',
        sub=True,
    )

    registry = AgentRegistry(agents_dir, _GLOBAL_RAW)

    assert len(registry.agents_with_channel("telegram")) == 1
    assert registry.agents_with_channel("telegram")[0].id == "principal"


def test_sub_agents_dont_trigger_channel_uniqueness_validation(tmp_path: Path) -> None:
    """Dos sub-agentes con el mismo token NO levantan ConfigError (no tienen canales)."""
    agents_dir = tmp_path / "agents"
    for sub_id in ("worker_a", "worker_b"):
        _write_agent_with_channels(
            agents_dir,
            sub_id,
            '  telegram:\n    enabled: true\n    token: "SAME-TOKEN"\n',
            sub=True,
        )

    # No debe lanzar — la validación de unicidad solo aplica a agentes regulares
    registry = AgentRegistry(agents_dir, _GLOBAL_RAW)

    assert {a.id for a in registry.list_sub_agents()} == {"worker_a", "worker_b"}


def test_registry_empty_sub_agents_dir_is_fine(tmp_path: Path) -> None:
    """Si no existe el directorio sub/, se carga normalmente sin error."""
    agents_dir = tmp_path / "agents"
    _write_agent(agents_dir, "principal")

    registry = AgentRegistry(agents_dir, _GLOBAL_RAW)

    assert [a.id for a in registry.list_all()] == ["principal"]
    assert registry.list_sub_agents() == []


def _write_sub_agent_with_memory(agents_dir: Path, agent_id: str, memory_block: str | None) -> None:
    """Escribe un sub-agente con bloque memories: opcional."""
    body = f'name: "{agent_id}"\ndescription: "sub agente"\nsystem_prompt: "soy un test"\n'
    if memory_block is not None:
        body += memory_block
    write_agent(agents_dir, agent_id, body, sub=True)


def test_sub_agent_memory_default_false_when_not_specified(tmp_path: Path) -> None:
    """Sub-agente sin bloque memories: → consolidation.enabled debe ser false (default override)."""
    agents_dir = tmp_path / "agents"
    global_raw = {
        **_GLOBAL_RAW,
        "memories": {"db_filename": "data/inaki.db", "consolidation": {"enabled": True}},
    }

    _write_sub_agent_with_memory(agents_dir, "worker", memory_block=None)

    registry = AgentRegistry(agents_dir, global_raw)

    worker = registry.get("worker")
    assert worker.memories.consolidation.enabled is False, (
        "consolidation.enabled debe forzarse a false cuando el sub-agente no lo especifica"
    )


def test_sub_agent_memory_enabled_explicit_true_is_respected(tmp_path: Path) -> None:
    """Sub-agente con consolidation.enabled: true explícito → se respeta, no se pisa."""
    agents_dir = tmp_path / "agents"
    global_raw = {
        **_GLOBAL_RAW,
        "memories": {"db_filename": "data/inaki.db", "consolidation": {"enabled": False}},
    }

    _write_sub_agent_with_memory(
        agents_dir,
        "stateful_worker",
        memory_block="memories:\n  consolidation:\n    enabled: true\n",
    )

    registry = AgentRegistry(agents_dir, global_raw)

    worker = registry.get("stateful_worker")
    assert worker.memories.consolidation.enabled is True, (
        "consolidation.enabled: true explícito en el sub-agente debe respetarse"
    )


def test_sub_agent_capture_default_false_when_not_specified(tmp_path: Path) -> None:
    """Sub-agente sin bloque memories: → capture.enabled debe ser false (default de rol).

    Un one-shot no persiste memoria por su cuenta; en particular el sub-agente
    extractor, sin ``tools.allowed``, vería un ``memory create`` cuando se le pide JSON.
    """
    agents_dir = tmp_path / "agents"
    global_raw = {
        **_GLOBAL_RAW,
        "memories": {"db_filename": "data/inaki.db", "capture": {"enabled": True}},
    }

    _write_sub_agent_with_memory(agents_dir, "worker", memory_block=None)

    registry = AgentRegistry(agents_dir, global_raw)

    worker = registry.get("worker")
    assert worker.memories.capture.enabled is False, (
        "capture.enabled debe forzarse a false cuando el sub-agente no lo especifica"
    )


def test_sub_agent_capture_enabled_explicit_true_is_respected(tmp_path: Path) -> None:
    """Sub-agente con capture.enabled: true explícito → se respeta, no se pisa."""
    agents_dir = tmp_path / "agents"
    global_raw = {
        **_GLOBAL_RAW,
        "memories": {"db_filename": "data/inaki.db", "capture": {"enabled": False}},
    }

    _write_sub_agent_with_memory(
        agents_dir,
        "capturing_worker",
        memory_block="memories:\n  capture:\n    enabled: true\n",
    )

    registry = AgentRegistry(agents_dir, global_raw)

    worker = registry.get("capturing_worker")
    assert worker.memories.capture.enabled is True, (
        "capture.enabled: true explícito en el sub-agente debe respetarse"
    )


def test_sub_agent_memory_enabled_explicit_false_is_respected(tmp_path: Path) -> None:
    """Sub-agente con consolidation.enabled: false explícito → se respeta (no es no-op)."""
    agents_dir = tmp_path / "agents"
    global_raw = {
        **_GLOBAL_RAW,
        "memories": {"db_filename": "data/inaki.db", "consolidation": {"enabled": True}},
    }

    _write_sub_agent_with_memory(
        agents_dir, "worker", memory_block="memories:\n  consolidation:\n    enabled: false\n"
    )

    registry = AgentRegistry(agents_dir, global_raw)

    assert registry.get("worker").memories.consolidation.enabled is False


def test_regular_agent_memory_default_inherited_from_global(tmp_path: Path) -> None:
    """Agente regular SIN consolidation.enabled hereda del global (no se fuerza a false)."""
    agents_dir = tmp_path / "agents"
    global_raw = {
        **_GLOBAL_RAW,
        "memories": {"db_filename": "data/inaki.db", "consolidation": {"enabled": True}},
    }

    _write_agent(agents_dir, "principal")  # sin bloque memories

    registry = AgentRegistry(agents_dir, global_raw)

    assert registry.get("principal").memories.consolidation.enabled is True, (
        "agentes regulares heredan consolidation.enabled del global — "
        "solo sub-agentes son default-false"
    )


# ---------------------------------------------------------------------------
# Presupuestos de delegación: default global, override per-agente, error en sub
# ---------------------------------------------------------------------------


def _write_raw(agents_dir: Path, agent_id: str, extra_yaml: str, *, sub: bool = False) -> None:
    """Agente de prueba con un bloque YAML extra en su ``config.yaml``."""
    _write_agent(agents_dir, agent_id, sub=sub)
    config = agent_dir(agents_dir, agent_id, sub=sub) / "config.yaml"
    previous = config.read_text(encoding="utf-8") if config.exists() else ""
    config.write_text(previous + extra_yaml, encoding="utf-8")


def test_global_delegation_budgets_start_and_are_inherited(tmp_path: Path) -> None:
    """Regresión: ``delegation.timeout_seconds`` en el global abortaba TODOS los agentes.

    El merge arrastraba el bloque global al ``AgentDelegationConfig``, que no
    declaraba los presupuestos, y la carga fallaba como "clave desconocida"
    culpando al fichero del agente.
    """
    agents_dir = tmp_path / "agents"
    _write_agent(agents_dir, "principal")  # sin bloque delegation
    _write_agent(agents_dir, "worker", sub=True)
    global_raw = {**_GLOBAL_RAW, "delegation": {"timeout_seconds": 120}}

    registry = AgentRegistry(agents_dir, global_raw)

    delegation = registry.get("principal").delegation
    assert delegation.timeout_seconds == 120
    assert delegation.max_iterations_per_sub == 10
    assert registry.get("worker").delegation.timeout_seconds == 120


def test_agent_overrides_global_budgets(tmp_path: Path) -> None:
    agents_dir = tmp_path / "agents"
    _write_raw(agents_dir, "coordinador", "delegation:\n  enabled: true\n  timeout_seconds: 300\n")
    _write_agent(agents_dir, "otro")
    global_raw = {
        **_GLOBAL_RAW,
        "delegation": {"timeout_seconds": 120, "max_iterations_per_sub": 4},
    }

    registry = AgentRegistry(agents_dir, global_raw)

    coordinator = registry.get("coordinador").delegation
    assert coordinator.timeout_seconds == 300
    assert coordinator.max_iterations_per_sub == 4  # no lo declara: hereda
    assert registry.get("otro").delegation.timeout_seconds == 120


@pytest.mark.parametrize("field", ["timeout_seconds", "max_iterations_per_sub"])
def test_delegation_budget_in_sub_agent_aborts(tmp_path: Path, field: str) -> None:
    """El sub no delega: el presupuesto lo fija el caller. Ignorarlo mentiría."""
    agents_dir = tmp_path / "agents"
    _write_agent(agents_dir, "principal")
    _write_raw(agents_dir, "worker", f"delegation:\n  {field}: 300\n", sub=True)

    with pytest.raises(ConfigError) as exc:
        AgentRegistry(agents_dir, _GLOBAL_RAW)

    message = str(exc.value)
    assert f"delegation.{field}" in message
    assert "sub/worker" in message
    assert "agente que delega" in message


# --- delegation.grant_workdir (REQ-BGW-1): lo fija el caller, igual que los presupuestos ------


def test_global_grant_workdir_is_inherited_and_agent_overrides_it(tmp_path: Path) -> None:
    """REQ-BGW-1 S2: default en ``global.yaml``, override en ``agents/main/<id>/config.yaml``."""
    agents_dir = tmp_path / "agents"
    _write_raw(agents_dir, "ana", "delegation:\n  enabled: true\n  grant_workdir: true\n")
    _write_raw(agents_dir, "beto", "delegation:\n  enabled: true\n  grant_workdir: false\n")
    _write_agent(agents_dir, "carla")
    global_raw = {**_GLOBAL_RAW, "delegation": {"grant_workdir": False}}

    without_global = AgentRegistry(agents_dir, global_raw)

    assert without_global.get("ana").delegation.grant_workdir is True
    assert without_global.get("beto").delegation.grant_workdir is False
    assert without_global.get("carla").delegation.grant_workdir is False

    with_global = AgentRegistry(agents_dir, {**_GLOBAL_RAW, "delegation": {"grant_workdir": True}})

    assert with_global.get("ana").delegation.grant_workdir is True
    assert with_global.get("beto").delegation.grant_workdir is False  # el agente pisa al global
    assert with_global.get("carla").delegation.grant_workdir is True  # hereda


def test_undeclared_grant_workdir_is_false(tmp_path: Path) -> None:
    agents_dir = tmp_path / "agents"
    _write_agent(agents_dir, "principal")

    registry = AgentRegistry(agents_dir, _GLOBAL_RAW)

    assert registry.get("principal").delegation.grant_workdir is False


def test_grant_workdir_in_sub_agent_aborts_naming_the_field(tmp_path: Path) -> None:
    """REQ-BGW-1 S3: el sub no delega, así que ahí el flag no tendría efecto."""
    agents_dir = tmp_path / "agents"
    _write_agent(agents_dir, "principal")
    _write_raw(agents_dir, "worker", "delegation:\n  grant_workdir: true\n", sub=True)

    with pytest.raises(ConfigError) as exc:
        AgentRegistry(agents_dir, _GLOBAL_RAW)

    message = str(exc.value)
    assert "delegation.grant_workdir" in message
    assert "sub/worker" in message
    assert "lo fija el agente que delega" in message
