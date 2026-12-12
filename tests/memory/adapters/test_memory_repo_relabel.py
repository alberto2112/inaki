"""Tests de ``SQLiteMemoryRepository.relabel_scope`` (SQLite real) — ISM-8, ISM-9, CI-3."""

from __future__ import annotations

import pytest

from inaki.kernel.domain.memory import MemoryEntry
from inaki.memory.adapters.sqlite_memory_repo import SQLiteMemoryRepository
from inaki.shared.identity import IdentityScope

_SOURCE = IdentityScope("telegram", "123")
_TARGET = IdentityScope("user", "alberto")


class _FakeEmbedder:
    async def embed_passage(self, text: str) -> list[float]:
        return [0.1] * 384

    async def embed_query(self, text: str) -> list[float]:
        return [0.1] * 384


@pytest.fixture
def repo(tmp_path):
    return SQLiteMemoryRepository(str(tmp_path / "mem.db"), _FakeEmbedder())


def _entry(content: str, *, agent_id: str = "a1", channel: str, chat_id: str) -> MemoryEntry:
    return MemoryEntry(
        content=content,
        embedding=[0.1] * 384,
        relevance=0.9,
        tags=[],
        agent_id=agent_id,
        channel=channel,
        chat_id=chat_id,
    )


async def _scope_of(repo, agent_id: str, channel: str, chat_id: str) -> list[str]:
    entries = await repo.get_recent(50, agent_id=agent_id, channel=channel, chat_id=chat_id)
    return sorted(e.content for e in entries)


async def test_moves_only_source_scope(repo):
    await repo.store(_entry("mio 1", channel="telegram", chat_id="123"))
    await repo.store(_entry("mio 2", channel="telegram", chat_id="123"))
    await repo.store(_entry("ajeno", channel="telegram", chat_id="999"))

    moved = await repo.relabel_scope("a1", _SOURCE, _TARGET)

    assert moved == 2
    assert await _scope_of(repo, "a1", "user", "alberto") == ["mio 1", "mio 2"]
    assert await _scope_of(repo, "a1", "telegram", "123") == []
    assert await _scope_of(repo, "a1", "telegram", "999") == ["ajeno"]


async def test_does_not_touch_other_agent(repo):
    await repo.store(_entry("de a1", agent_id="a1", channel="telegram", chat_id="123"))
    await repo.store(_entry("de a2", agent_id="a2", channel="telegram", chat_id="123"))

    moved = await repo.relabel_scope("a1", _SOURCE, _TARGET)

    assert moved == 1
    assert await _scope_of(repo, "a2", "telegram", "123") == ["de a2"]
    assert await _scope_of(repo, "a2", "user", "alberto") == []


async def test_groups_intact(repo):
    await repo.store(_entry("privado", channel="telegram", chat_id="123"))
    await repo.store(_entry("grupo", channel="telegram", chat_id="-100123"))

    await repo.relabel_scope("a1", _SOURCE, _TARGET)

    assert await _scope_of(repo, "a1", "telegram", "-100123") == ["grupo"]
    assert await _scope_of(repo, "a1", "user", "alberto") == ["privado"]


async def test_idempotent(repo):
    await repo.store(_entry("mio", channel="telegram", chat_id="123"))

    first = await repo.relabel_scope("a1", _SOURCE, _TARGET)
    second = await repo.relabel_scope("a1", _SOURCE, _TARGET)

    assert (first, second) == (1, 0)
    assert await _scope_of(repo, "a1", "user", "alberto") == ["mio"]
