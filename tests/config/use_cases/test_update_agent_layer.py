"""Tests unitarios para UpdateAgentLayerUseCase + lógica de tri-estado."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from inaki.config.ports import IConfigRepository, LayerName
from inaki.config.use_cases.update_agent_layer import (
    TristateField,
    TristateValue,
    UpdateAgentLayerUseCase,
)


@pytest.fixture()
def repo() -> MagicMock:
    repo = MagicMock(spec=IConfigRepository)
    repo.read_layer.return_value = {}
    return repo


# ---------------------------------------------------------------------------
# Routing de capa
# ---------------------------------------------------------------------------


def test_writes_to_agent_layer_by_default(repo: MagicMock) -> None:
    uc = UpdateAgentLayerUseCase(repo)
    uc.execute("dev", {})

    layer_written = repo.write_layer.call_args[0][0]
    assert layer_written == LayerName.AGENT


def test_credentials_go_to_agent_layer(repo: MagicMock) -> None:
    """Las credenciales del agente se escriben en AGENT — ya no hay capa de secrets."""
    uc = UpdateAgentLayerUseCase(repo)
    uc.execute("dev", {"channels": {"telegram": {"token": "T"}}})

    layer_written, data_written, *_ = repo.write_layer.call_args[0]
    assert layer_written == LayerName.AGENT
    assert data_written["channels"]["telegram"]["token"] == "T"


def test_global_layer_raises_error(repo: MagicMock) -> None:
    uc = UpdateAgentLayerUseCase(repo)
    with pytest.raises(ValueError, match="solo acepta capas de agente"):
        uc.execute("dev", {}, layer=LayerName.GLOBAL)


def test_writes_to_sub_agent_layer(repo: MagicMock) -> None:
    uc = UpdateAgentLayerUseCase(repo)
    uc.execute("researcher", {}, layer=LayerName.SUB_AGENT)

    assert repo.write_layer.call_args[0][0] == LayerName.SUB_AGENT


def test_credentials_go_to_sub_agent_layer(repo: MagicMock) -> None:
    """Mismo carril para el sub-agente: las credenciales van a SUB_AGENT."""
    uc = UpdateAgentLayerUseCase(repo)
    uc.execute("researcher", {"llm": {"api_key": "sk"}}, layer=LayerName.SUB_AGENT)

    layer_written, data_written, *_ = repo.write_layer.call_args[0]
    assert layer_written == LayerName.SUB_AGENT
    assert data_written["llm"]["api_key"] == "sk"


def test_passes_agent_id_to_repo(repo: MagicMock) -> None:
    uc = UpdateAgentLayerUseCase(repo)
    uc.execute("mi-agente", {"name": "Nuevo"})

    _, kwargs = repo.write_layer.call_args
    positional = repo.write_layer.call_args[0]
    # agent_id se pasa como keyword
    assert repo.write_layer.call_args.kwargs.get("agent_id") == "mi-agente" or (
        len(positional) >= 3 and positional[2] == "mi-agente"
    )


# ---------------------------------------------------------------------------
# Tri-estado memory.llm.*
# ---------------------------------------------------------------------------


def test_tristate_inherit_deletes_key(repo: MagicMock) -> None:
    """INHERIT → la clave debe estar AUSENTE del YAML resultante."""
    repo.read_layer.return_value = {"memory": {"llm": {"model": "valor-viejo"}}}
    uc = UpdateAgentLayerUseCase(repo)
    uc.execute(
        "dev",
        {"memory": {"llm": {"model": TristateField(TristateValue.INHERIT)}}},
    )

    data = repo.write_layer.call_args[0][1]
    assert "model" not in data.get("memory", {}).get("llm", {})


def test_tristate_override_value_writes_value(repo: MagicMock) -> None:
    """OVERRIDE_VALOR → la clave tiene el valor explícito."""
    uc = UpdateAgentLayerUseCase(repo)
    uc.execute(
        "dev",
        {"memory": {"llm": {"model": TristateField(TristateValue.OVERRIDE_VALUE, "claude-haiku")}}},
    )

    data = repo.write_layer.call_args[0][1]
    assert data["memory"]["llm"]["model"] == "claude-haiku"


def test_tristate_override_null_writes_null(repo: MagicMock) -> None:
    """OVERRIDE_NULL → la clave está presente con valor None (null explícito)."""
    uc = UpdateAgentLayerUseCase(repo)
    uc.execute(
        "dev",
        {"memory": {"llm": {"reasoning_effort": TristateField(TristateValue.OVERRIDE_NULL)}}},
    )

    data = repo.write_layer.call_args[0][1]
    llm_override = data["memory"]["llm"]
    assert "reasoning_effort" in llm_override
    assert llm_override["reasoning_effort"] is None


def test_tristate_inherit_does_not_delete_other_fields(repo: MagicMock) -> None:
    """INHERIT en un campo no afecta a los otros campos del mismo sub-dict."""
    repo.read_layer.return_value = {"memory": {"llm": {"model": "viejo", "temperature": 0.5}}}
    uc = UpdateAgentLayerUseCase(repo)
    uc.execute(
        "dev",
        {"memory": {"llm": {"model": TristateField(TristateValue.INHERIT)}}},
    )

    data = repo.write_layer.call_args[0][1]
    llm = data["memory"]["llm"]
    assert "model" not in llm
    assert llm.get("temperature") == 0.5
