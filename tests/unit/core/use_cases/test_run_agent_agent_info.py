"""Tests para la API pública de info de agente de RunAgentUseCase.

Cubre Fix 1 — Judgment Day:
  - get_agent_info() retorna AgentInfoDTO con id, name, description del agente.
  - Evita acceso directo a _cfg desde adapters externos.
"""

from __future__ import annotations

import pytest

from inaki.kernel.run_agent import RunAgentUseCase
from inaki.app.settings import build_run_agent_settings

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def use_case(
    agent_config, mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools
) -> RunAgentUseCase:
    """Instancia de RunAgentUseCase con todos los colaboradores mockeados."""
    return RunAgentUseCase(
        llm=mock_llm,
        memory=mock_memory,
        embedder=mock_embedder,
        skills=mock_skills,
        history=mock_history,
        tools=mock_tools,
        settings=build_run_agent_settings(agent_config),
    )


# ---------------------------------------------------------------------------
# Fix 1 — get_agent_info()
# ---------------------------------------------------------------------------


def test_get_agent_info_returns_id(use_case: RunAgentUseCase, agent_config) -> None:
    """get_agent_info() expone el id del agente sin acceso a _cfg."""
    info = use_case.get_agent_info()
    assert info.id == agent_config.id


def test_get_agent_info_returns_name(use_case: RunAgentUseCase, agent_config) -> None:
    """get_agent_info() expone el nombre del agente."""
    info = use_case.get_agent_info()
    assert info.name == agent_config.name


def test_get_agent_info_returns_description(use_case: RunAgentUseCase, agent_config) -> None:
    """get_agent_info() expone la descripción del agente."""
    info = use_case.get_agent_info()
    assert info.description == agent_config.description


def test_get_agent_info_returns_correct_type(use_case: RunAgentUseCase) -> None:
    """get_agent_info() retorna un objeto con los tres campos esperados."""
    info = use_case.get_agent_info()
    assert hasattr(info, "id")
    assert hasattr(info, "name")
    assert hasattr(info, "description")
