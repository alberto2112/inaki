"""Tests unitarios para DeleteAgentUseCase."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from inaki.config.ports import IConfigRepository, LayerName
from inaki.config.use_cases.delete_agent import DeleteAgentUseCase
from inaki.shared.errors import AgentNotFoundError


@pytest.fixture()
def repo() -> MagicMock:
    repo = MagicMock(spec=IConfigRepository)
    repo.layer_exists.return_value = True
    return repo


def test_deletes_agent_yaml(repo: MagicMock) -> None:
    """Llama a delete_layer con la capa AGENT."""
    uc = DeleteAgentUseCase(repo)
    uc.execute("dev")

    repo.delete_layer.assert_called_once_with(LayerName.AGENT, agent_id="dev")


def test_deletes_single_layer_with_credentials(repo: MagicMock) -> None:
    """El agente tiene UN solo archivo: borrarlo se lleva sus credenciales.

    Ya no queda un ``agents/{id}.secrets.yaml`` huérfano que borrar aparte.
    """
    uc = DeleteAgentUseCase(repo)
    uc.execute("dev")

    layers_deleted = [call[0][0] for call in repo.delete_layer.call_args_list]
    assert layers_deleted == [LayerName.AGENT]


def test_nonexistent_agent_raises_error(repo: MagicMock) -> None:
    """Si el agente no existe, lanza AgentNotFoundError sin llamar a delete_layer."""
    repo.layer_exists.return_value = False

    uc = DeleteAgentUseCase(repo)
    with pytest.raises(AgentNotFoundError):
        uc.execute("inexistente")

    repo.delete_layer.assert_not_called()


def test_checks_existence_in_layer_it_will_delete(repo: MagicMock) -> None:
    """El chequeo de existencia se hace sobre la capa pedida, no sobre otra."""
    uc = DeleteAgentUseCase(repo)
    uc.execute("dev")

    repo.layer_exists.assert_called_once_with(LayerName.AGENT, agent_id="dev")


def test_deletes_sub_agent_in_sub_agent_layer(repo: MagicMock) -> None:
    """Con layer=SUB_AGENT elimina la capa de sub-agente."""
    uc = DeleteAgentUseCase(repo)
    uc.execute("researcher", layer=LayerName.SUB_AGENT)

    repo.delete_layer.assert_called_once_with(LayerName.SUB_AGENT, agent_id="researcher")


def test_nonexistent_sub_agent_raises_error(repo: MagicMock) -> None:
    """El sub-agente inexistente también lanza AgentNotFoundError."""
    repo.layer_exists.return_value = False

    uc = DeleteAgentUseCase(repo)
    with pytest.raises(AgentNotFoundError):
        uc.execute("inexistente", layer=LayerName.SUB_AGENT)

    repo.layer_exists.assert_called_once_with(LayerName.SUB_AGENT, agent_id="inexistente")
    repo.delete_layer.assert_not_called()


def test_execute_invalid_layer_raises_error(repo: MagicMock) -> None:
    """Una capa que no sea AGENT/SUB_AGENT en execute lanza ValueError."""
    uc = DeleteAgentUseCase(repo)
    with pytest.raises(ValueError, match="AGENT o SUB_AGENT"):
        uc.execute("x", layer=LayerName.GLOBAL)

    repo.delete_layer.assert_not_called()
