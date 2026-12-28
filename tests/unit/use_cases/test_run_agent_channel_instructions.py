"""Instrucciones de la conversación ``(channel, chat_id)`` en el system prompt, en cualquier canal."""

from __future__ import annotations

import pytest

from inaki.app.settings import build_run_agent_settings
from inaki.kernel.domain.llm_response import LLMResponse
from inaki.kernel.run_agent import RunAgentUseCase
from inaki.shared.identity import IdentityScope

HEADING = "## Instructions for this conversation"


@pytest.fixture
def uc(mock_llm, mock_memory, mock_embedder, mock_skills, mock_history, mock_tools, agent_config):
    mock_skills.list_all.return_value = []
    mock_tools.get_schemas.return_value = []
    mock_llm.complete.return_value = LLMResponse.of_text("ok")
    return RunAgentUseCase(
        llm=mock_llm,
        memory=mock_memory,
        embedder=mock_embedder,
        skills=mock_skills,
        history=mock_history,
        tools=mock_tools,
        settings=build_run_agent_settings(agent_config),
    )


def _prompt(mock_llm) -> str:
    return mock_llm.complete.call_args.args[1]


@pytest.mark.parametrize(("channel", "chat_id"), [("gateway", "s1"), ("telegram", "-100123")])
async def test_instructions_enter_the_prompt_on_any_channel(
    uc, mock_llm, mock_history, agent_config, channel: str, chat_id: str
) -> None:
    mock_history.load_instructions.return_value = "Respondé siempre en inglés."

    await uc.execute("hola", channel=channel, chat_id=chat_id)

    prompt = _prompt(mock_llm)
    assert HEADING in prompt
    assert "Respondé siempre en inglés." in prompt
    mock_history.load_instructions.assert_awaited_once_with(
        agent_config.id, IdentityScope(channel, chat_id)
    )


async def test_the_prompt_says_they_win_over_the_agent_notes(uc, mock_llm, mock_history) -> None:
    mock_history.load_instructions.return_value = "Sé breve."

    await uc.execute("hola", channel="telegram", chat_id="1")

    section = _prompt(mock_llm).split(HEADING)[1]
    assert "take precedence" in section.split("Sé breve.")[0]


async def test_an_unnamed_conversation_is_not_queried(uc, mock_llm, mock_history) -> None:
    mock_history.load_instructions.return_value = "Sé breve."

    await uc.execute("hola")

    assert HEADING not in _prompt(mock_llm)
    mock_history.load_instructions.assert_not_awaited()


async def test_without_instructions_no_section(uc, mock_llm, mock_history) -> None:
    mock_history.load_instructions.return_value = ""

    await uc.execute("hola", channel="gateway", chat_id="s1")

    assert HEADING not in _prompt(mock_llm)


async def test_a_failing_read_does_not_break_the_turn(uc, mock_llm, mock_history) -> None:
    mock_history.load_instructions.side_effect = RuntimeError("db caída")

    response = await uc.execute("hola", channel="gateway", chat_id="s1")

    assert response == "ok"
    assert HEADING not in _prompt(mock_llm)


async def test_an_injected_turn_has_no_instructions(uc, mock_llm, mock_history) -> None:
    """El turno efímero nunca toca ``history.db``."""
    mock_history.load_instructions.return_value = "Sé breve."

    await uc.execute_injected(
        history=[],
        status=None,
        user_input="hola",
        ctx=None,
        channel="gateway",
        chat_id="efimera",
        identity=None,
    )

    assert HEADING not in _prompt(mock_llm)
    mock_history.load_instructions.assert_not_awaited()


async def test_existing_extra_sections_are_kept(uc, mock_llm, mock_history) -> None:
    uc.set_extra_system_sections(["SECCION-DISCOVERY"])
    mock_history.load_instructions.return_value = "Sé breve."

    await uc.execute("hola", channel="gateway", chat_id="s1")

    prompt = _prompt(mock_llm)
    assert prompt.index("SECCION-DISCOVERY") < prompt.index("Sé breve.")
