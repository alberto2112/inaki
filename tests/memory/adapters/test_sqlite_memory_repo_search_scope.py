"""``search_with_scores`` filtered by agent and conversation scope.

Real SQLite (sqlite-vec loaded by the adapter). The filter has to apply BEFORE
the top-k cut: when many memories of other scopes are closer to the query, the
scope's own memory must still come back.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from inaki.kernel.domain.memory import MemoryEntry
from inaki.memory.adapters.sqlite_memory_repo import SQLiteMemoryRepository

_DIM = 384


class _NoEmbedder:
    async def embed_passage(self, text: str) -> list[float]:
        raise AssertionError("not used")

    async def embed_query(self, text: str) -> list[float]:
        raise AssertionError("not used")


def _vec(hot: int) -> list[float]:
    v = [0.0] * _DIM
    v[hot] = 1.0
    return v


QUERY = _vec(0)
NEAR = QUERY
FAR = [0.6 if i == 0 else 0.8 if i == 1 else 0.0 for i in range(_DIM)]


@pytest.fixture
def repo(tmp_path):
    return SQLiteMemoryRepository(db_path=str(tmp_path / "m.db"), embedder=_NoEmbedder())


def _entry(
    content: str,
    embedding: list[float],
    *,
    agent_id: str | None = "inaki",
    channel: str | None = "user",
    chat_id: str | None = "alberto",
) -> MemoryEntry:
    return MemoryEntry(
        content=content,
        embedding=embedding,
        relevance=0.9,
        tags=[],
        created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        agent_id=agent_id,
        channel=channel,
        chat_id=chat_id,
    )


async def test_scope_filter_applies_before_the_top_k_cut(repo):
    for i in range(10):
        await repo.store(_entry(f"group {i}", NEAR, channel="telegram", chat_id="-100"))
    own = _entry("alberto's", FAR)
    await repo.store(own)

    scored = await repo.search_with_scores(
        QUERY, top_k=3, agent_id="inaki", channel="user", chat_id="alberto"
    )

    assert [e.id for e, _ in scored] == [own.id]


async def test_agent_filter_excludes_other_agents_and_unowned_rows(repo):
    mine = _entry("mine", FAR)
    await repo.store(mine)
    await repo.store(_entry("other agent", NEAR, agent_id="anacleto"))
    await repo.store(_entry("no agent", NEAR, agent_id=None))

    scored = await repo.search_with_scores(QUERY, top_k=5, agent_id="inaki")

    assert [e.id for e, _ in scored] == [mine.id]


async def test_agent_only_filter_spans_every_scope_of_the_agent(repo):
    a = _entry("a", NEAR)
    b = _entry("b", FAR, channel="telegram", chat_id="-100")
    await repo.store(a)
    await repo.store(b)
    await repo.store(_entry("other agent", NEAR, agent_id="anacleto"))

    scored = await repo.search_with_scores(QUERY, top_k=5, agent_id="inaki")

    assert [e.id for e, _ in scored] == [a.id, b.id]


async def test_filtered_scores_match_the_unfiltered_cosine(repo):
    e = _entry("x", FAR)
    await repo.store(e)

    [(_, unfiltered)] = await repo.search_with_scores(QUERY, top_k=1)
    [(_, filtered)] = await repo.search_with_scores(QUERY, top_k=1, agent_id="inaki")

    assert filtered == pytest.approx(unfiltered)
    assert filtered == pytest.approx(0.6, abs=1e-4)


async def test_filtered_search_skips_deleted_rows(repo):
    e = _entry("x", NEAR)
    await repo.store(e)
    await repo.delete(e.id)

    assert await repo.search_with_scores(QUERY, top_k=5, agent_id="inaki") == []


async def test_no_filter_keeps_the_previous_behaviour(repo):
    a = _entry("a", NEAR, agent_id="anacleto", channel=None, chat_id=None)
    b = _entry("b", FAR)
    await repo.store(a)
    await repo.store(b)

    scored = await repo.search_with_scores(QUERY, top_k=5)

    assert [e.id for e, _ in scored] == [a.id, b.id]
