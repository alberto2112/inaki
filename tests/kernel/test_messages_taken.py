"""``IIntermediateSink.messages_taken``: the kernel says which waiting messages it just read."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from inaki.app.settings import build_run_agent_settings
from inaki.kernel._turn_pipeline import PersistingIntermediateSink, RecordingIntermediateSink
from inaki.kernel.domain.llm_response import LLMResponse
from inaki.kernel.ports.channel_port import IIntermediateSink, OutboundIntermediateSink
from inaki.kernel.run_agent import RunAgentUseCase
from inaki.memory.adapters.sqlite_history_store import HistoryStoreSettings, SQLiteHistoryStore
from inaki.shared.message import Message, MessageDelivery, Role

QUEUED = MessageDelivery.QUEUED
DEPOSITED = MessageDelivery.DEPOSITED


class _Sink(IIntermediateSink):
    def __init__(self) -> None:
        self.taken: list[list[str]] = []

    async def emit(self, text: str) -> None:
        return None

    async def messages_taken(self, messages: Sequence[Message]) -> None:
        self.taken.append([m.content for m in messages])


@pytest.fixture
def history(tmp_path: Path) -> SQLiteHistoryStore:
    return SQLiteHistoryStore(HistoryStoreSettings(db_filename=str(tmp_path / "h.db")))


@pytest.fixture
def agent(
    history: SQLiteHistoryStore,
    agent_config: Any,
    mock_llm: Any,
    mock_memory: Any,
    mock_embedder: Any,
    mock_skills: Any,
    mock_tools: Any,
) -> RunAgentUseCase:
    agent_config.id = "dev"
    return RunAgentUseCase(
        llm=mock_llm,
        memory=mock_memory,
        embedder=mock_embedder,
        skills=mock_skills,
        history=history,
        tools=mock_tools,
        settings=build_run_agent_settings(agent_config),
    )


async def _add(
    history: SQLiteHistoryStore,
    text: str,
    delivery: MessageDelivery | None = None,
    role: Role = Role.USER,
) -> int:
    row = await history.append(
        "dev", Message(role=role, content=text, delivery=delivery), "gateway", "s1"
    )
    assert row is not None
    return row


def _seen(llm: Any, call: int = 0) -> list[tuple[str, str]]:
    args = llm.complete.await_args_list[call]
    messages = args.kwargs.get("messages") or args.args[0]
    return [(m.role.value, m.content) for m in messages]


async def _execute(agent: RunAgentUseCase, sink: _Sink, **kw: Any) -> str:
    return await agent.execute(channel="gateway", chat_id="s1", intermediate_sink=sink, **kw)


async def test_a_queued_message_is_reported_once_the_model_is_about_to_see_it(
    agent: RunAgentUseCase, history: SQLiteHistoryStore, mock_llm: Any
) -> None:
    sink = _Sink()
    turn = await _add(history, "turn")
    reported_before_the_call: list[int] = []

    async def complete(messages: list[Message], *a: Any, **k: Any) -> LLMResponse:
        reported_before_the_call.append(len(sink.taken))
        if len(reported_before_the_call) == 1:
            await _add(history, "queued", QUEUED)
            await _add(history, "from another channel")
        return LLMResponse.of_text("ok")

    mock_llm.complete = AsyncMock(side_effect=complete)
    await _execute(agent, sink, user_input="turn", user_row_id=turn)

    assert sink.taken == [["queued"]]
    assert reported_before_the_call == [0, 1]


async def test_the_deposited_messages_in_the_context_are_reported_when_the_turn_starts(
    agent: RunAgentUseCase, history: SQLiteHistoryStore, mock_llm: Any
) -> None:
    sink = _Sink()
    await _add(history, "file", DEPOSITED)
    turn = await _add(history, "turn")
    await _execute(agent, sink, user_input="turn", user_row_id=turn)
    assert sink.taken == [["file"]]
    assert "file" in str(_seen(mock_llm))


async def test_a_turn_for_the_leftovers_reads_them_after_the_previous_answer(
    agent: RunAgentUseCase, history: SQLiteHistoryStore, mock_llm: Any
) -> None:
    sink = _Sink()
    await _add(history, "one")
    await _add(history, "two", QUEUED)
    await _add(history, "three", QUEUED)
    await _add(history, "answer one", role=Role.ASSISTANT)

    await _execute(agent, sink, take_queued=True)

    seen = _seen(mock_llm)
    assert [r for r, _ in seen][:2] == ["user", "assistant"]
    after = " ".join(c for _, c in seen[2:])
    assert after.index("two") < after.index("three")
    assert sink.taken == [["two", "three"]]
    assert mock_llm.complete.await_count == 1


async def test_a_turn_for_the_leftovers_does_nothing_when_they_were_withdrawn(
    agent: RunAgentUseCase, history: SQLiteHistoryStore, mock_llm: Any
) -> None:
    sink = _Sink()
    await _add(history, "a question a failed turn never answered")
    assert await _execute(agent, sink, take_queued=True) == ""
    assert mock_llm.complete.await_count == 0
    assert sink.taken == []


@pytest.mark.parametrize("wrap", ["recording", "persisting"])
async def test_the_turn_wrappers_forward_the_notice(wrap: str) -> None:
    inner = _Sink()
    sink: IIntermediateSink = (
        RecordingIntermediateSink(inner)
        if wrap == "recording"
        else PersistingIntermediateSink(inner, AsyncMock())
    )
    await sink.messages_taken([Message(role=Role.USER, content="q")])
    assert inner.taken == [["q"]]


async def test_the_outbound_view_hands_the_notice_to_the_channel_and_survives_a_failure() -> None:
    outbound = MagicMock()
    outbound.messages_taken = AsyncMock(side_effect=RuntimeError("down"))
    message = Message(role=Role.USER, content="q")
    await OutboundIntermediateSink(outbound, "marta/s1").messages_taken([message])
    outbound.messages_taken.assert_awaited_once_with(chat_id="marta/s1", messages=[message])


@pytest.mark.parametrize("user_input", ["turn", None])
async def test_what_a_restart_left_goes_between_the_last_answer_and_the_new_message(
    agent: RunAgentUseCase, history: SQLiteHistoryStore, mock_llm: Any, user_input: str | None
) -> None:
    sink = _Sink()
    await _add(history, "one")
    await _add(history, "left", QUEUED)
    await _add(history, "answer one", role=Role.ASSISTANT)
    turn = await _add(history, "turn")

    await _execute(agent, sink, user_input=user_input, user_row_id=turn)

    text = " ".join(c for _, c in _seen(mock_llm))
    assert text.index("answer one") < text.index("left") < text.index("turn")
    assert sink.taken == [["left"]]
