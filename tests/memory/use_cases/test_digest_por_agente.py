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
from inaki.memory.use_cases.regenerar_digests import RegenerarDigestsFaltantes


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


def _settings(tmp_path: Path) -> MemorySettings:
    return MemorySettings(
        digest_size=5,
        digest_template=str(tmp_path / "mem" / "digest_{agent_id}_{channel}_{chat_id}.md"),
    )


def test_el_default_del_vo_incluye_el_agente() -> None:
    assert MemorySettings().digest_template == "mem/digest_{agent_id}_{channel}_{chat_id}.md"


def test_la_ruta_resuelta_incluye_el_agente_sanitizado(tmp_path) -> None:
    ruta = _settings(tmp_path).resolved_digest_path("a/1", "telegram", "-100")
    assert ruta.name == "digest_a_1_telegram_-100.md"


async def test_dos_agentes_con_el_mismo_scope_no_se_pisan(tmp_path, memory) -> None:
    settings = _settings(tmp_path)
    await memory.store(_entry("de a1", "a1", "user", "alberto"))
    await memory.store(_entry("de a2", "a2", "user", "alberto"))

    await DigestWriter(memory, agent_id="a1", settings=settings).write("user", "alberto")
    await DigestWriter(memory, agent_id="a2", settings=settings).write("user", "alberto")

    p1 = settings.resolved_digest_path("a1", "user", "alberto")
    p2 = settings.resolved_digest_path("a2", "user", "alberto")
    assert p1 != p2
    assert "de a1" in p1.read_text(encoding="utf-8")
    assert "de a2" not in p1.read_text(encoding="utf-8")
    assert "de a2" in p2.read_text(encoding="utf-8")


async def test_list_scopes_filtra_por_agente_y_excluye_borrados(memory) -> None:
    await memory.store(_entry("x", "a1", "telegram", "1"))
    await memory.store(_entry("y", "a1", "user", "alberto"))
    await memory.store(_entry("z", "a2", "telegram", "9"))
    borrada = _entry("w", "a1", "telegram", "7")
    await memory.store(borrada)
    await memory.delete(borrada.id)

    assert sorted(await memory.list_scopes("a1")) == [("telegram", "1"), ("user", "alberto")]
    assert await memory.list_scopes("a2") == [("telegram", "9")]
    assert await memory.list_scopes("nadie") == []


async def test_regenera_el_digest_faltante_por_agente_y_scope(tmp_path, memory) -> None:
    settings = _settings(tmp_path)
    await memory.store(_entry("de a1", "a1", "telegram", "1"))
    await memory.store(_entry("de a1 b", "a1", "user", "alberto"))
    await memory.store(_entry("de a2", "a2", "telegram", "1"))
    uc = RegenerarDigestsFaltantes(
        memory=memory,
        digest=DigestWriter(memory, agent_id="a1", settings=settings),
        settings=settings,
        agent_id="a1",
    )

    regenerados = await uc.execute()

    assert regenerados == 2
    assert "de a1" in settings.resolved_digest_path("a1", "telegram", "1").read_text("utf-8")
    assert settings.resolved_digest_path("a1", "user", "alberto").exists()
    assert not settings.resolved_digest_path("a2", "telegram", "1").exists()


async def test_no_reescribe_un_digest_existente(tmp_path, memory) -> None:
    settings = _settings(tmp_path)
    await memory.store(_entry("de a1", "a1", "telegram", "1"))
    ruta = settings.resolved_digest_path("a1", "telegram", "1")
    ruta.parent.mkdir(parents=True)
    ruta.write_text("a mano", encoding="utf-8")
    uc = RegenerarDigestsFaltantes(
        memory=memory,
        digest=DigestWriter(memory, agent_id="a1", settings=settings),
        settings=settings,
        agent_id="a1",
    )

    assert await uc.execute() == 0
    assert ruta.read_text(encoding="utf-8") == "a mano"


async def test_un_fallo_loguea_error_y_no_aborta(tmp_path, memory, caplog) -> None:
    settings = _settings(tmp_path)

    class _Roto:
        async def list_scopes(self, agent_id):
            raise RuntimeError("db caída")

    uc = RegenerarDigestsFaltantes(
        memory=_Roto(),  # type: ignore[arg-type]
        digest=DigestWriter(memory, agent_id="a1", settings=settings),
        settings=settings,
        agent_id="a1",
    )
    with caplog.at_level(logging.ERROR):
        assert await uc.execute() == 0

    assert any("a1" in r.message and "digest" in r.message.lower() for r in caplog.records)
