"""Tests unitarios para CreateAgentUseCase."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from inaki.config.ports import IConfigRepository, LayerName
from inaki.config.use_cases.create_agent import CreateAgentUseCase
from inaki.shared.errors import AgentAlreadyExistsError


@pytest.fixture()
def repo() -> MagicMock:
    repo = MagicMock(spec=IConfigRepository)
    repo.layer_exists.return_value = False
    return repo


def test_creates_new_agent(repo: MagicMock) -> None:
    """Si el id no existe, crea agents/{id}.yaml con los datos básicos."""
    uc = CreateAgentUseCase(repo)
    uc.execute("nuevo", name="Nuevo Agente")

    repo.write_layer.assert_called_once()
    layer, data, *rest = repo.write_layer.call_args[0]
    assert layer == LayerName.AGENT
    assert data["id"] == "nuevo"
    assert data["name"] == "Nuevo Agente"


def test_agent_already_exists_raises_error(repo: MagicMock) -> None:
    """Si el id ya existe, lanza AgentYaExisteError sin escribir ningún archivo."""
    repo.layer_exists.return_value = True

    uc = CreateAgentUseCase(repo)
    with pytest.raises(AgentAlreadyExistsError) as exc_info:
        uc.execute("existente", name="X")

    assert exc_info.value.agent_id == "existente"
    repo.write_layer.assert_not_called()


def test_creates_single_file_with_credentials(repo: MagicMock) -> None:
    """El agente vive en UN archivo: las credenciales van al mismo YAML.

    Ya no existe un ``agents/{id}.secrets.yaml`` que crear aparte.
    """
    uc = CreateAgentUseCase(repo)
    uc.execute(
        "nuevo",
        name="Nuevo",
        template_extra={"channels": {"telegram": {"token": "T"}}},
    )

    layers_written = [call[0][0] for call in repo.write_layer.call_args_list]
    assert layers_written == [LayerName.AGENT]

    data = repo.write_layer.call_args[0][1]
    assert data["channels"]["telegram"]["token"] == "T"


def test_extra_template_is_merged(repo: MagicMock) -> None:
    """Los campos del template_extra se incluyen en el YAML generado."""
    uc = CreateAgentUseCase(repo)
    uc.execute(
        "dev",
        name="Dev",
        template_extra={"llm": {"model": "claude-haiku"}},
    )

    data = repo.write_layer.call_args[0][1]
    assert data.get("llm", {}).get("model") == "claude-haiku"


def test_system_prompt_custom(repo: MagicMock) -> None:
    """El system_prompt custom se usa en vez del template base."""
    uc = CreateAgentUseCase(repo)
    uc.execute("dev", name="Dev", system_prompt="Mi prompt personalizado.")

    data = repo.write_layer.call_args[0][1]
    assert data["system_prompt"] == "Mi prompt personalizado."


def test_layer_exists_checks_agent_layer(repo: MagicMock) -> None:
    """Verifica la existencia en la capa AGENT, que es la única del agente."""
    uc = CreateAgentUseCase(repo)
    uc.execute("nuevo", name="Nuevo")

    layer_checked = repo.layer_exists.call_args[0][0]
    assert layer_checked == LayerName.AGENT


def test_creates_sub_agent_in_sub_agent_layer(repo: MagicMock) -> None:
    """Con layer=SUB_AGENT escribe y chequea existencia en la capa de sub-agente."""
    uc = CreateAgentUseCase(repo)
    uc.execute("researcher", name="Researcher", layer=LayerName.SUB_AGENT)

    assert repo.layer_exists.call_args[0][0] == LayerName.SUB_AGENT
    layer, data, *_ = repo.write_layer.call_args[0]
    assert layer == LayerName.SUB_AGENT
    assert data["id"] == "researcher"


def test_invalid_layer_raises_error(repo: MagicMock) -> None:
    """Una capa que no sea AGENT/SUB_AGENT lanza ValueError sin escribir."""
    uc = CreateAgentUseCase(repo)
    with pytest.raises(ValueError, match="AGENT o SUB_AGENT"):
        uc.execute("x", name="X", layer=LayerName.GLOBAL)

    repo.write_layer.assert_not_called()
