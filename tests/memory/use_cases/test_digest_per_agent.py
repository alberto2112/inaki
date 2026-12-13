"""El digest se aísla POR AGENTE: dos agentes con el mismo scope no comparten fichero.

Un chat privado de Telegram tiene el mismo ``chat_id`` en todos los bots y la identidad
``("user", id)`` es la misma para todos los agentes: sin el agente en la ruta, el último
en escribir pisaba el digest del otro y el turno leía recuerdos ajenos.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from inaki.kernel.domain.agent_settings import MemorySettings
from inaki.kernel.domain.memory import MemoryEntry
from inaki.memory.adapters.sqlite_memory_repo import SQLiteMemoryRepository
from inaki.memory.use_cases.digest import DigestWriter
from inaki.memory.use_cases.regenerate_digests import RegenerateMissingDigests
from inaki.shared.identity import IdentityScope


class _FakeEmbedder:
    async def embed_passage(self, text: str) -> list[float]:
        return [0.1] * 384

    async def embed_query(self, text: str) -> list[float]:
        return [0.1] * 384


def _entry(content: str, agent_id: str, channel: str, chat_id: str) -> MemoryEntry:
    return MemoryEntry(
        content=content,
        embedding=[0.1] * 384,
        relevance=0.9,
        tags=[],
        agent_id=agent_id,
        channel=channel,
        chat_id=chat_id,
    )


@pytest.fixture
def memory(tmp_path):
    return SQLiteMemoryRepository(str(tmp_path / "mem.db"), _FakeEmbedder())


def _digest(settings: MemorySettings, channel: str, chat_id: str) -> Path:
    """La ruta del digest de un scope que SÍ tiene carpeta de entidad."""
    path = settings.digest_file(IdentityScope(channel, chat_id))
    assert path is not None
    return path


def _settings(tmp_path: Path, agent_id: str = "a1") -> MemorySettings:
    """Settings de un agente: su carpeta es ``agents/main/<id>/``."""
    return MemorySettings(digest_size=5, agent_dir=str(tmp_path / "agents" / "main" / agent_id))


def test_vo_default_has_no_agent_folder() -> None:
    """Sin ``agent_dir`` (sub-agente) no hay digest en ningún scope."""
    settings = MemorySettings()
    assert settings.agent_dir == ""
    assert settings.digest_file(IdentityScope("user", "alberto")) is None


def test_digest_file_is_inside_the_agent_folder(tmp_path) -> None:
    settings = _settings(tmp_path)
    folder = tmp_path / "agents" / "main" / "a1"
    assert settings.digest_file(IdentityScope("user", "alberto")) == (
        folder / "people" / "alberto" / "digest.md"
    )
    assert settings.digest_file(IdentityScope("telegram", "-100")) == (
        folder / "groups" / "telegram" / "-100" / "digest.md"
    )


async def test_two_agents_with_same_scope_do_not_overwrite_each_other(tmp_path, memory) -> None:
    s1, s2 = _settings(tmp_path, "a1"), _settings(tmp_path, "a2")
    await memory.store(_entry("de a1", "a1", "user", "alberto"))
    await memory.store(_entry("de a2", "a2", "user", "alberto"))

    await DigestWriter(memory, agent_id="a1", settings=s1).write("user", "alberto")
    await DigestWriter(memory, agent_id="a2", settings=s2).write("user", "alberto")

    p1 = _digest(s1, "user", "alberto")
    p2 = _digest(s2, "user", "alberto")
    assert p1 != p2
    assert "de a1" in p1.read_text(encoding="utf-8")
    assert "de a2" not in p1.read_text(encoding="utf-8")
    assert "de a2" in p2.read_text(encoding="utf-8")


async def test_list_scopes_filters_by_agent_and_excludes_deleted(memory) -> None:
    await memory.store(_entry("x", "a1", "telegram", "1"))
    await memory.store(_entry("y", "a1", "user", "alberto"))
    await memory.store(_entry("z", "a2", "telegram", "9"))
    deleted = _entry("w", "a1", "telegram", "7")
    await memory.store(deleted)
    await memory.delete(deleted.id)

    assert sorted(await memory.list_scopes("a1")) == [("telegram", "1"), ("user", "alberto")]
    assert await memory.list_scopes("a2") == [("telegram", "9")]
    assert await memory.list_scopes("nadie") == []


async def test_regenerates_missing_digest_per_agent_and_scope(tmp_path, memory) -> None:
    settings = _settings(tmp_path)
    other = _settings(tmp_path, "a2")
    await memory.store(_entry("de a1", "a1", "telegram", "1"))
    await memory.store(_entry("de a1 b", "a1", "user", "alberto"))
    await memory.store(_entry("de a2", "a2", "telegram", "1"))
    uc = RegenerateMissingDigests(
        memory=memory,
        digest=DigestWriter(memory, agent_id="a1", settings=settings),
        settings=settings,
        agent_id="a1",
    )

    regenerated = await uc.execute()

    assert regenerated == 2
    assert "de a1" in _digest(settings, "telegram", "1").read_text("utf-8")
    assert _digest(settings, "user", "alberto").exists()
    assert not _digest(other, "telegram", "1").exists()


async def test_regeneration_skips_scopes_without_entity_folder(tmp_path, memory) -> None:
    """Un recuerdo global (sin canal/chat) no tiene carpeta: no se cuenta ni se escribe."""
    settings = _settings(tmp_path)
    await memory.store(_entry("global", "a1", "", ""))
    await memory.store(_entry("de a1", "a1", "telegram", "1"))
    uc = RegenerateMissingDigests(
        memory=memory,
        digest=DigestWriter(memory, agent_id="a1", settings=settings),
        settings=settings,
        agent_id="a1",
    )

    assert await uc.execute() == 1


async def test_does_not_rewrite_existing_digest(tmp_path, memory) -> None:
    settings = _settings(tmp_path)
    await memory.store(_entry("de a1", "a1", "telegram", "1"))
    path = _digest(settings, "telegram", "1")
    path.parent.mkdir(parents=True)
    path.write_text("a mano", encoding="utf-8")
    uc = RegenerateMissingDigests(
        memory=memory,
        digest=DigestWriter(memory, agent_id="a1", settings=settings),
        settings=settings,
        agent_id="a1",
    )

    assert await uc.execute() == 0
    assert path.read_text(encoding="utf-8") == "a mano"


async def test_failure_logs_error_and_does_not_abort(tmp_path, memory, caplog) -> None:
    settings = _settings(tmp_path)

    class _Broken:
        async def list_scopes(self, agent_id):
            raise RuntimeError("db caída")

    uc = RegenerateMissingDigests(
        memory=_Broken(),  # type: ignore[arg-type]
        digest=DigestWriter(memory, agent_id="a1", settings=settings),
        settings=settings,
        agent_id="a1",
    )
    with caplog.at_level(logging.ERROR):
        assert await uc.execute() == 0

    assert any("a1" in r.message and "digest" in r.message.lower() for r in caplog.records)
