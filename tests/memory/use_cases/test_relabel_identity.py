"""Tests de ``RelabelIdentityUseCase`` (SQLite real) — ISM-8 (a)(b)(c), ISM-9, CI-3."""

from __future__ import annotations

from pathlib import Path

import pytest

from inaki.kernel.domain.agent_settings import MemorySettings
from inaki.kernel.domain.memory import MemoryEntry
from inaki.kernel.ports.identity_port import IIdentityRelabeler
from inaki.memory.adapters.sqlite_history_store import (
    HistoryStoreSettings,
    SQLiteHistoryStore,
)
from inaki.memory.adapters.sqlite_memory_repo import SQLiteMemoryRepository
from inaki.memory.use_cases.digest import DigestWriter
from inaki.memory.use_cases.relabel_identity import RelabelIdentityUseCase
from inaki.shared.identity import IdentityScope

SOURCE = IdentityScope("telegram", "123")
TARGET = IdentityScope("user", "alberto")
AG = "a1"


class _FakeEmbedder:
    async def embed_passage(self, text: str) -> list[float]:
        return [0.1] * 384

    async def embed_query(self, text: str) -> list[float]:
        return [0.1] * 384


def _entry(content: str, agent_id: str, scope: IdentityScope) -> MemoryEntry:
    return MemoryEntry(
        content=content,
        embedding=[0.1] * 384,
        relevance=0.9,
        tags=[],
        agent_id=agent_id,
        channel=scope.channel,
        chat_id=scope.chat_id,
    )


@pytest.fixture
def memory(tmp_path):
    return SQLiteMemoryRepository(str(tmp_path / "mem.db"), _FakeEmbedder())


def _build(tmp_path: Path, memory, agent_id: str, *, agent_dir: str | None = None):
    """Arma el use case de UN agente: history propio, memoria compartida y su carpeta."""
    folder = agent_dir if agent_dir is not None else str(tmp_path / "agents" / "main" / agent_id)
    settings = MemorySettings(digest_size=5, agent_dir=folder)
    history = SQLiteHistoryStore(
        HistoryStoreSettings(db_filename=str(tmp_path / f"h_{agent_id}.db"))
    )
    digest = DigestWriter(memory, agent_id=agent_id, settings=settings)
    uc = RelabelIdentityUseCase(history=history, memory=memory, digest=digest, settings=settings)
    return uc, history, settings


async def test_moves_memories_and_regenerates_digest(tmp_path, memory):
    uc, history, settings = _build(tmp_path, memory, "a1")
    await memory.store(_entry("le gusta el mate", "a1", SOURCE))

    assert isinstance(uc, IIdentityRelabeler)

    moved = await uc.relabel("a1", SOURCE, TARGET)

    assert moved == 1
    assert await memory.get_recent(5, agent_id="a1", channel="user", chat_id="alberto")
    digest = settings.digest_file(TARGET)
    assert digest == tmp_path / "agents" / "main" / "a1" / "people" / "alberto" / "digest.md"
    assert "le gusta el mate" in digest.read_text(encoding="utf-8")
    # La conversación de origen queda apuntando a la identidad (la lee el turno).
    assert await history.load_identity("a1", "telegram", "123") == TARGET


async def test_deletes_old_digest(tmp_path, memory):
    uc, _, settings = _build(tmp_path, memory, "a1")
    await memory.store(_entry("dato", "a1", SOURCE))
    old = settings.digest_file(SOURCE)
    assert old == tmp_path / "agents" / "main" / "a1" / "groups" / "telegram" / "123" / "digest.md"
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_text("digest viejo", encoding="utf-8")

    await uc.relabel("a1", SOURCE, TARGET)

    assert not old.exists()
    assert settings.digest_file(TARGET).exists()


async def test_does_not_delete_the_digest_if_source_and_target_share_folder(tmp_path, memory):
    """Reetiquetar a la misma identidad no borra el digest recién escrito."""
    uc, _, settings = _build(tmp_path, memory, "a1")
    await memory.store(_entry("dato", "a1", TARGET))

    await uc.relabel("a1", TARGET, TARGET)

    path = settings.digest_file(TARGET)
    assert path.exists()
    assert "dato" in path.read_text(encoding="utf-8")


async def test_agent_without_folder_relabels_without_digests(tmp_path, memory):
    """Un agente sin carpeta (sub-agente) mueve los recuerdos pero no escribe ni borra digests."""
    uc, _, settings = _build(tmp_path, memory, "a1", agent_dir="")
    await memory.store(_entry("dato", "a1", SOURCE))

    assert await uc.relabel("a1", SOURCE, TARGET) == 1
    assert settings.digest_file(TARGET) is None
    assert [p for p in tmp_path.iterdir() if p.suffix != ".db"] == []


async def test_idempotent_twice(tmp_path, memory):
    uc, _, settings = _build(tmp_path, memory, "a1")
    await memory.store(_entry("dato", "a1", SOURCE))

    first = await uc.relabel("a1", SOURCE, TARGET)
    second = await uc.relabel("a1", SOURCE, TARGET)

    assert (first, second) == (1, 0)
    entries = await memory.get_recent(10, agent_id="a1", channel="user", chat_id="alberto")
    assert [e.content for e in entries] == ["dato"]
    assert "dato" in settings.digest_file(TARGET).read_text(encoding="utf-8")


async def test_two_agents_without_crossover(tmp_path, memory):
    uc1, h1, s1 = _build(tmp_path, memory, "a1")
    _, h2, _ = _build(tmp_path, memory, "a2")
    await memory.store(_entry("de a1", "a1", SOURCE))
    await memory.store(_entry("de a2", "a2", SOURCE))

    await uc1.relabel("a1", SOURCE, TARGET)

    assert [
        e.content
        for e in await memory.get_recent(5, agent_id="a1", channel="user", chat_id="alberto")
    ] == ["de a1"]
    assert [
        e.content
        for e in await memory.get_recent(5, agent_id="a2", channel="telegram", chat_id="123")
    ] == ["de a2"]
    assert await memory.get_recent(5, agent_id="a2", channel="user", chat_id="alberto") == []
    assert await h1.load_identity("a1", "telegram", "123") == TARGET
    assert await h2.load_identity("a2", "telegram", "123") is None
    assert "de a2" not in s1.digest_file(TARGET).read_text(encoding="utf-8")


async def test_does_not_touch_the_digest_of_another_agent(tmp_path, memory):
    uc, _, settings = _build(tmp_path, memory, "a1")
    _, _, other = _build(tmp_path, memory, "a2")
    await memory.store(_entry("dato", "a1", SOURCE))
    old = settings.digest_file(SOURCE)
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_text("digest viejo", encoding="utf-8")
    foreign = other.digest_file(SOURCE)
    foreign.parent.mkdir(parents=True, exist_ok=True)
    foreign.write_text("digest de a2", encoding="utf-8")

    await uc.relabel("a1", SOURCE, TARGET)

    assert not old.exists()
    assert foreign.read_text(encoding="utf-8") == "digest de a2", (
        "no borra el digest de otro agente"
    )
    assert settings.digest_file(TARGET).exists()
    assert not other.digest_file(TARGET).exists()
