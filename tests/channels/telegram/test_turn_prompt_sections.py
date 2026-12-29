"""Secciones del system prompt en un turno de Telegram, con un ``RunAgentUseCase`` real.

El use case es uno por agente y lo comparten todos sus canales: lo que Telegram agrega
para un turno no puede borrar lo que fijó el ensamblador ni verse en otro turno.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from inaki.app.settings import build_run_agent_settings
from inaki.kernel.domain.llm_response import LLMResponse
from inaki.kernel.run_agent import RunAgentUseCase
from inaki.shared.message import Message, Role
from tests.channels.telegram.conftest import ADMISSION_PRIVATE

DISCOVERY = "SECCION-DISCOVERY"
BROADCAST = "CONTEXTO-BROADCAST"


@pytest.fixture
def uc(mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools, agent_config):
    mock_skills.list_all.return_value = []
    mock_tools.get_schemas.return_value = []
    mock_llm.complete.return_value = LLMResponse.of_text("ok")
    mock_history.load.return_value = [Message(role=Role.USER, content="ana said: hola")]
    use_case = RunAgentUseCase(
        llm=mock_llm,
        memory=mock_memory,
        embedder=mock_embedder,
        skills=mock_skills,
        history=mock_history,
        tools=mock_tools,
        settings=build_run_agent_settings(agent_config),
    )
    use_case.set_extra_system_sections([DISCOVERY])
    return use_case


@pytest.fixture
def turns(make_bot, uc):
    bot, ports = make_bot()
    ports.run_agent = uc
    runner = bot._turns
    runner._app = SimpleNamespace(bot=AsyncMock())
    runner._egress = SimpleNamespace(emit=AsyncMock())
    runner._receiver = MagicMock()
    runner._receiver.render.return_value = BROADCAST
    return runner


def _update() -> MagicMock:
    update = MagicMock()
    update.effective_chat.id = 1234567
    update.effective_user.id = 1234567
    update.message.reply_text = AsyncMock()
    return update


def _prompts(mock_llm) -> list[str]:
    return [call.args[1] for call in mock_llm.complete.call_args_list]


async def test_private_turns_keep_the_delegation_section(turns, mock_llm) -> None:
    for _ in range(2):
        await turns.run(_update(), "hola", ADMISSION_PRIVATE, chat_type="private")

    prompts = _prompts(mock_llm)
    assert len(prompts) == 2
    assert all(DISCOVERY in prompt for prompt in prompts)


async def test_group_turn_adds_its_context_without_removing_delegation(turns, mock_llm) -> None:
    assert await turns.run_group("-100", "group", {}) is True

    (prompt,) = _prompts(mock_llm)
    assert DISCOVERY in prompt
    assert BROADCAST in prompt


async def test_other_channel_after_a_group_turn(turns, uc, mock_llm) -> None:
    await turns.run_group("-100", "group", {})
    await uc.execute("hola", channel="gateway", chat_id="s1")

    prompt = _prompts(mock_llm)[-1]
    assert DISCOVERY in prompt
    assert BROADCAST not in prompt


async def test_group_context_does_not_reach_a_simultaneous_turn(turns, uc, mock_llm) -> None:
    in_llm, release = asyncio.Event(), asyncio.Event()

    async def complete(*args: object, **kwargs: object) -> LLMResponse:
        if not in_llm.is_set():
            in_llm.set()
            await release.wait()
        return LLMResponse.of_text("ok")

    mock_llm.complete.side_effect = complete
    group = asyncio.create_task(turns.run_group("-100", "group", {}))
    await asyncio.wait_for(in_llm.wait(), 5)
    await uc.execute("hola", channel="gateway", chat_id="s1")
    release.set()
    await group

    group_prompt, other_prompt = _prompts(mock_llm)
    assert BROADCAST in group_prompt
    assert BROADCAST not in other_prompt
    assert DISCOVERY in other_prompt
