"""Scope of the ``memory`` tool: each turn sees its own agent and conversation.

``search``/``list`` read the turn's scope; ``search_all``/``list_all`` read every
scope of the agent and are operator-only (declared by the tool, enforced by the
kernel through ``ToolRegistry.requires_operator``). ``update``/``delete`` act only
on the agent's own memories.
"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from inaki.kernel.domain.agent_settings import CaptureSettings
from inaki.kernel.domain.memory import MemoryEntry
from inaki.memory.tools.memory_tool import MemoryTool
from inaki.shared.identity import IdentityScope
from inaki.tools.registry import ToolRegistry

ALBERTO = IdentityScope("user", "alberto")


def _entry(
    *,
    memory_id: str = "m-1",
    agent_id: str | None = "inaki",
    channel: str | None = "user",
    chat_id: str | None = "alberto",
) -> MemoryEntry:
    return MemoryEntry(
        id=memory_id,
        content="likes tea",
        embedding=[0.1] * 384,
        relevance=0.9,
        tags=[],
        created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        agent_id=agent_id,
        channel=channel,
        chat_id=chat_id,
    )


def _tool(memory, embedder, *, identity=ALBERTO, capture=None) -> MemoryTool:
    return MemoryTool(
        memory=memory,
        embedder=embedder,
        agent_id="inaki",
        get_identity=lambda: identity,
        digest=AsyncMock(),
        capture=capture or CaptureSettings(),
    )


# -- search / list: the turn's scope ------------------------------------------


async def test_search_reads_only_the_agent_and_the_turn_scope(mock_memory, mock_embedder):
    tool = _tool(mock_memory, mock_embedder)

    await tool.execute(operation="search", query="tea")

    kwargs = mock_memory.search_with_scores.call_args.kwargs
    assert (kwargs["agent_id"], kwargs["channel"], kwargs["chat_id"]) == (
        "inaki",
        "user",
        "alberto",
    )


async def test_search_in_a_group_reads_the_group_scope(mock_memory, mock_embedder):
    tool = _tool(mock_memory, mock_embedder, identity=IdentityScope("telegram", "-100"))

    await tool.execute(operation="search", query="tea")

    kwargs = mock_memory.search_with_scores.call_args.kwargs
    assert (kwargs["agent_id"], kwargs["channel"], kwargs["chat_id"]) == (
        "inaki",
        "telegram",
        "-100",
    )


async def test_search_without_identity_stays_inside_the_agent(mock_memory, mock_embedder):
    tool = _tool(mock_memory, mock_embedder, identity=None)

    await tool.execute(operation="search", query="tea")

    kwargs = mock_memory.search_with_scores.call_args.kwargs
    assert (kwargs["agent_id"], kwargs["channel"], kwargs["chat_id"]) == ("inaki", None, None)


# -- search_all / list_all: every scope of the agent ---------------------------


async def test_search_all_reads_every_scope_of_the_agent(mock_memory, mock_embedder):
    mock_memory.search_with_scores.return_value = [
        (_entry(channel="telegram", chat_id="-100"), 0.8)
    ]
    tool = _tool(mock_memory, mock_embedder)

    result = await tool.execute(operation="search_all", query="tea", top_k=3)

    assert result.success is True
    assert "scope=(telegram, -100)" in result.output
    mock_memory.search_with_scores.assert_awaited_once_with(
        [0.1] * 384, top_k=3, agent_id="inaki", channel=None, chat_id=None
    )


async def test_search_all_requires_a_query(mock_memory, mock_embedder):
    result = await _tool(mock_memory, mock_embedder).execute(operation="search_all", query=" ")

    assert result.success is False
    assert "query" in result.output.lower()
    mock_memory.search_with_scores.assert_not_awaited()


async def test_list_all_reads_every_scope_of_the_agent(mock_memory, mock_embedder):
    mock_memory.get_recent.return_value = [_entry(channel="telegram", chat_id="-100")]
    tool = _tool(mock_memory, mock_embedder)

    result = await tool.execute(operation="list_all")

    assert result.success is True
    assert "m-1" in result.output
    mock_memory.get_recent.assert_awaited_once_with(
        10, agent_id="inaki", channel=None, chat_id=None
    )


@pytest.mark.parametrize("capture_enabled", [False, True])
def test_only_the_all_operations_require_the_operator(capture_enabled, mock_embedder):
    tool = _tool(AsyncMock(), mock_embedder, capture=CaptureSettings(enabled=capture_enabled))
    registry = ToolRegistry(embedder=MagicMock())
    registry.register(tool)

    free = ["search", "list", "update", "delete"] + (["create"] if capture_enabled else [])
    for operation in free:
        assert registry.requires_operator("memory", {"operation": operation}) is False, operation
    for operation in ("search_all", "list_all"):
        assert registry.requires_operator("memory", {"operation": operation}) is True, operation
    assert registry.requires_operator("memory", {}) is True


def test_schema_offers_the_all_operations(mock_embedder):
    tool = _tool(AsyncMock(), mock_embedder)

    enum = tool.parameters_schema["properties"]["operation"]["enum"]

    assert {"search_all", "list_all"} <= set(enum)


# -- update / delete: only the agent's own memories ----------------------------


async def test_update_refuses_a_memory_of_another_agent(mock_memory, mock_embedder):
    mock_memory.get_by_id.return_value = _entry(agent_id="anacleto")
    tool = _tool(mock_memory, mock_embedder)

    result = await tool.execute(operation="update", memory_id="m-1", content="x")

    assert result.success is False
    assert "m-1" in result.output
    mock_memory.update.assert_not_awaited()


async def test_delete_refuses_a_memory_of_another_agent(mock_memory, mock_embedder):
    mock_memory.get_by_id.return_value = _entry(agent_id=None)
    tool = _tool(mock_memory, mock_embedder)

    result = await tool.execute(operation="delete", memory_id="m-1")

    assert result.success is False
    mock_memory.delete.assert_not_awaited()


async def test_delete_accepts_an_own_memory_of_another_scope(mock_memory, mock_embedder):
    own_elsewhere = _entry(channel="telegram", chat_id="-100")
    mock_memory.get_by_id.return_value = own_elsewhere
    mock_memory.delete.return_value = own_elsewhere
    tool = _tool(mock_memory, mock_embedder)

    result = await tool.execute(operation="delete", memory_id="m-1")

    assert result.success is True
    mock_memory.delete.assert_awaited_once_with("m-1")


# -- create: dedup only against the same agent and scope -----------------------


async def test_create_dedups_only_inside_the_agent_and_the_turn_scope(mock_memory, mock_embedder):
    tool = _tool(mock_memory, mock_embedder, capture=CaptureSettings(enabled=True))

    await tool.execute(operation="create", content="likes tea")

    kwargs = mock_memory.search_with_scores.call_args.kwargs
    assert (kwargs["agent_id"], kwargs["channel"], kwargs["chat_id"]) == (
        "inaki",
        "user",
        "alberto",
    )
