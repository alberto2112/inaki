"""Tests unitarios para ListAgentsUseCase."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from inaki.config.ports import IConfigRepository
from inaki.config.use_cases.list_agents import ListAgentsUseCase


@pytest.fixture()
def repo() -> MagicMock:
    return MagicMock(spec=IConfigRepository)


def test_lists_agents(repo: MagicMock) -> None:
    """Devuelve la lista que retorna el repo."""
    repo.list_agents.return_value = ["dev", "general", "scheduler"]

    uc = ListAgentsUseCase(repo)
    result = uc.execute()

    assert result == ["dev", "general", "scheduler"]
    repo.list_agents.assert_called_once()


def test_lists_empty(repo: MagicMock) -> None:
    """Si no hay agentes, devuelve lista vacía sin error."""
    repo.list_agents.return_value = []

    uc = ListAgentsUseCase(repo)
    assert uc.execute() == []


def test_lists_sub_agents(repo: MagicMock) -> None:
    """Con sub_agents=True usa list_sub_agents (no list_agents)."""
    repo.list_sub_agents.return_value = ["researcher", "summarizer"]

    uc = ListAgentsUseCase(repo)
    result = uc.execute(sub_agents=True)

    assert result == ["researcher", "summarizer"]
    repo.list_sub_agents.assert_called_once()
    repo.list_agents.assert_not_called()


def test_default_does_not_touch_sub_agents(repo: MagicMock) -> None:
    """Sin sub_agents usa list_agents y no llama a list_sub_agents."""
    repo.list_agents.return_value = ["dev"]

    uc = ListAgentsUseCase(repo)
    assert uc.execute() == ["dev"]
    repo.list_sub_agents.assert_not_called()
