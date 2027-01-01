"""El turno abre las tools del turno con su scope ya puesto, y las cierra al terminar."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from inaki.app.settings import build_run_agent_settings
from inaki.kernel.domain.agent_settings import OneShotSettings
from inaki.kernel.run_agent import RunAgentUseCase
from inaki.kernel.run_agent_one_shot import RunAgentOneShotUseCase
from inaki.shared.channel_context import ChannelContext, TurnScope, current_turn_scope
from inaki.shared.identity import IdentityScope


@pytest.fixture
def uc(
    tmp_path,
    agent_config,
    mock_llm,
    mock_memory,
    mock_embedder,
    mock_skills,
    mock_history,
    mock_tools,
) -> RunAgentUseCase:
    return RunAgentUseCase(
        llm=mock_llm,
        memory=mock_memory,
        embedder=mock_embedder,
        skills=mock_skills,
        history=mock_history,
        tools=mock_tools,
        settings=build_run_agent_settings(agent_config, agent_dir=str(tmp_path)),
    )


@pytest.fixture(autouse=True)
def _loop():
    async def answer(*_args, **_kw) -> str:
        return "ok"

    with patch("inaki.kernel.run_agent.run_tool_loop", new=answer):
        yield


@pytest.fixture
def opened(mock_tools) -> list[TurnScope | None | str]:
    seen: list[TurnScope | None | str] = []

    @asynccontextmanager
    async def open_turn() -> AsyncIterator[None]:
        seen.append(current_turn_scope())
        try:
            yield
        finally:
            seen.append("closed")

    mock_tools.open_turn = open_turn
    return seen


async def test_execute_opens_the_turn_with_its_scope(uc, opened) -> None:
    ctx = ChannelContext(channel_type="gateway", user_id="marta", chat_id="s1")
    identity = IdentityScope("user", "marta")

    await uc.execute("hola", ctx=ctx, identity=identity)

    assert opened == [TurnScope("gateway", "s1", identity), "closed"]


async def test_execute_injected_opens_it_too(uc, opened) -> None:
    identity = IdentityScope("user", "marta")

    await uc.execute_injected(
        history=[],
        status=None,
        user_input="hola",
        ctx=None,
        channel="gateway",
        chat_id="eph:1",
        identity=identity,
    )

    assert opened == [TurnScope("gateway", "eph:1", identity), "closed"]


async def test_a_delegated_agent_opens_the_turn_on_its_own_registry() -> None:
    """Otro agente tiene OTRO registro: sin abrirlo, no vería lo que el dispositivo le otorgó."""
    opened: list[str] = []

    @asynccontextmanager
    async def open_turn() -> AsyncIterator[None]:
        opened.append("open")
        yield
        opened.append("closed")

    def schemas() -> list[dict]:
        assert opened == ["open"]
        return []

    tools = MagicMock()
    tools.open_turn = open_turn
    tools.get_schemas = schemas
    tools.unavailable_names.return_value = frozenset()
    child = RunAgentOneShotUseCase(
        llm=AsyncMock(),
        tools=tools,
        settings=OneShotSettings(agent_id="hijo", system_prompt="x"),
    )

    with patch("inaki.kernel.run_agent_one_shot.run_tool_loop", AsyncMock(return_value="ok")):
        assert await child.execute("tarea", None, 3, 5) == "ok"

    assert opened == ["open", "closed"]
