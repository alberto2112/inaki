"""Tests de ``SQLiteMemoryRepository.relabel_scope`` (SQLite real) — ISM-8, ISM-9, CI-3."""

from __future__ import annotations

import pytest

from inaki.kernel.domain.memory import MemoryEntry
from inaki.memory.adapters.sqlite_memory_repo import SQLiteMemoryRepository
from inaki.shared.identity import IdentityScope

_ORIGEN = IdentityScope("telegram", "123")
_DESTINO = IdentityScope("user", "alberto")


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


async def _scope_de(repo, agent_id: str, channel: str, chat_id: str) -> list[str]:
    entradas = await repo.get_recent(50, agent_id=agent_id, channel=channel, chat_id=chat_id)
    return sorted(e.content for e in entradas)


async def test_mueve_solo_scope_origen(repo):
    await repo.store(_entry("mio 1", channel="telegram", chat_id="123"))
    await repo.store(_entry("mio 2", channel="telegram", chat_id="123"))
    await repo.store(_entry("ajeno", channel="telegram", chat_id="999"))

    movidos = await repo.relabel_scope("a1", _ORIGEN, _DESTINO)

    assert movidos == 2
    assert await _scope_de(repo, "a1", "user", "alberto") == ["mio 1", "mio 2"]
    assert await _scope_de(repo, "a1", "telegram", "123") == []
    assert await _scope_de(repo, "a1", "telegram", "999") == ["ajeno"]


async def test_no_toca_otro_agente(repo):
    await repo.store(_entry("de a1", agent_id="a1", channel="telegram", chat_id="123"))
    await repo.store(_entry("de a2", agent_id="a2", channel="telegram", chat_id="123"))

    movidos = await repo.relabel_scope("a1", _ORIGEN, _DESTINO)

    assert movidos == 1
    assert await _scope_de(repo, "a2", "telegram", "123") == ["de a2"]
    assert await _scope_de(repo, "a2", "user", "alberto") == []


async def test_grupos_intactos(repo):
    await repo.store(_entry("privado", channel="telegram", chat_id="123"))
    await repo.store(_entry("grupo", channel="telegram", chat_id="-100123"))

    await repo.relabel_scope("a1", _ORIGEN, _DESTINO)

    assert await _scope_de(repo, "a1", "telegram", "-100123") == ["grupo"]
    assert await _scope_de(repo, "a1", "user", "alberto") == ["privado"]


async def test_idempotente(repo):
    await repo.store(_entry("mio", channel="telegram", chat_id="123"))

    primero = await repo.relabel_scope("a1", _ORIGEN, _DESTINO)
    segundo = await repo.relabel_scope("a1", _ORIGEN, _DESTINO)

    assert (primero, segundo) == (1, 0)
    assert await _scope_de(repo, "a1", "user", "alberto") == ["mio"]
