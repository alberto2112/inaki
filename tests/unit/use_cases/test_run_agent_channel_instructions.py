"""Instrucciones de conversación que aporta el canal dueño del scope ``(channel, chat_id)``."""

from __future__ import annotations

import pytest

from inaki.app.settings import build_run_agent_settings
from inaki.kernel.domain.llm_response import LLMResponse
from inaki.kernel.run_agent import RunAgentUseCase


class FakeSource:
    def __init__(self, texts: dict[str, str] | None = None, error: Exception | None = None):
        self._texts = texts or {}
        self._error = error
        self.requested: list[str] = []

    async def instructions(self, chat_id: str) -> str:
        self.requested.append(chat_id)
        if self._error is not None:
            raise self._error
        return self._texts.get(chat_id, "")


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


async def test_channel_instructions_enter_system_prompt(uc, mock_llm) -> None:
    source = FakeSource({"s1": "Respondé siempre en inglés."})
    uc.register_channel_instructions("gateway", source)

    await uc.execute("hola", channel="gateway", chat_id="s1")

    prompt = _prompt(mock_llm)
    assert "## Instructions for this conversation" in prompt
    assert "Respondé siempre en inglés." in prompt
    assert source.requested == ["s1"]


async def test_other_channel_does_not_query_source_or_receive_section(uc, mock_llm) -> None:
    source = FakeSource({"s1": "Respondé siempre en inglés."})
    uc.register_channel_instructions("gateway", source)

    await uc.execute("hola", channel="telegram", chat_id="s1")

    assert "Instructions for this conversation" not in _prompt(mock_llm)
    assert source.requested == []


async def test_without_instructions_no_section(uc, mock_llm) -> None:
    uc.register_channel_instructions("gateway", FakeSource({"s1": "   "}))

    await uc.execute("hola", channel="gateway", chat_id="s1")

    assert "Instructions for this conversation" not in _prompt(mock_llm)


async def test_failing_source_does_not_break_turn(uc, mock_llm) -> None:
    uc.register_channel_instructions("gateway", FakeSource(error=RuntimeError("db caída")))

    response = await uc.execute("hola", channel="gateway", chat_id="s1")

    assert response == "ok"
    assert "Instructions for this conversation" not in _prompt(mock_llm)


async def test_existing_extra_sections_are_kept(uc, mock_llm) -> None:
    uc.set_extra_system_sections(["SECCION-DISCOVERY"])
    uc.register_channel_instructions("gateway", FakeSource({"s1": "Sé breve."}))

    await uc.execute("hola", channel="gateway", chat_id="s1")

    prompt = _prompt(mock_llm)
    assert "SECCION-DISCOVERY" in prompt
    assert prompt.index("SECCION-DISCOVERY") < prompt.index("Sé breve.")
