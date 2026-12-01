"""Tests de ``ReetiquetarIdentidadUseCase`` (SQLite real) — ISM-8 (a)(b)(c), ISM-9, CI-3."""

from __future__ import annotations

from pathlib import Path

import pytest

from inaki.kernel.domain.agent_settings import MemorySettings
from inaki.kernel.domain.memory import MemoryEntry
from inaki.kernel.ports.identity_port import IReetiquetadorDeIdentidad
from inaki.memory.adapters.sqlite_history_store import (
    HistoryStoreSettings,
    SQLiteHistoryStore,
)
from inaki.memory.adapters.sqlite_memory_repo import SQLiteMemoryRepository
from inaki.memory.use_cases.digest import DigestWriter
from inaki.memory.use_cases.reetiquetar_identidad import ReetiquetarIdentidadUseCase
from inaki.shared.identity import IdentityScope

ORIGEN = IdentityScope("telegram", "123")
DESTINO = IdentityScope("user", "alberto")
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


def _armar(tmp_path: Path, memory, agent_id: str, *, template: str | None = None):
    """Arma el use case de UN agente: history propio, memoria y carpeta de digest compartidas."""
    settings = MemorySettings(
        digest_size=5,
        digest_template=template or str(tmp_path / "digest" / "{agent_id}_{channel}_{chat_id}.md"),
    )
    history = SQLiteHistoryStore(
        HistoryStoreSettings(db_filename=str(tmp_path / f"h_{agent_id}.db"))
    )
    digest = DigestWriter(memory, agent_id=agent_id, settings=settings)
    uc = ReetiquetarIdentidadUseCase(
        history=history, memory=memory, digest=digest, settings=settings
    )
    return uc, history, settings


async def test_mueve_recuerdos_y_regenera_digest(tmp_path, memory):
    uc, history, settings = _armar(tmp_path, memory, "a1")
    await memory.store(_entry("le gusta el mate", "a1", ORIGEN))

    assert isinstance(uc, IReetiquetadorDeIdentidad)

    movidos = await uc.reetiquetar("a1", ORIGEN, DESTINO)

    assert movidos == 1
    assert await memory.get_recent(5, agent_id="a1", channel="user", chat_id="alberto")
    digest = settings.resolved_digest_path(AG, "user", "alberto")
    assert "le gusta el mate" in digest.read_text(encoding="utf-8")
    # La conversación de origen queda apuntando a la identidad (la lee el turno).
    assert await history.load_identity("a1", "telegram", "123") == DESTINO


async def test_borra_digest_viejo(tmp_path, memory):
    uc, _, settings = _armar(tmp_path, memory, "a1")
    await memory.store(_entry("dato", "a1", ORIGEN))
    viejo = settings.resolved_digest_path(AG, "telegram", "123")
    viejo.parent.mkdir(parents=True, exist_ok=True)
    viejo.write_text("digest viejo", encoding="utf-8")

    await uc.reetiquetar("a1", ORIGEN, DESTINO)

    assert not viejo.exists()
    assert settings.resolved_digest_path(AG, "user", "alberto").exists()


async def test_no_borra_si_misma_ruta(tmp_path, memory):
    # Template legacy sin placeholders: todos los scopes comparten UN fichero.
    plantilla = str(tmp_path / "digest" / "unico.md")
    uc, _, settings = _armar(tmp_path, memory, "a1", template=plantilla)
    await memory.store(_entry("dato", "a1", ORIGEN))

    await uc.reetiquetar("a1", ORIGEN, DESTINO)

    ruta = settings.resolved_digest_path(AG, "user", "alberto")
    assert ruta == settings.resolved_digest_path(AG, "telegram", "123")
    assert ruta.exists()
    assert "dato" in ruta.read_text(encoding="utf-8")


async def test_idempotente_dos_veces(tmp_path, memory):
    uc, _, settings = _armar(tmp_path, memory, "a1")
    await memory.store(_entry("dato", "a1", ORIGEN))

    primero = await uc.reetiquetar("a1", ORIGEN, DESTINO)
    segundo = await uc.reetiquetar("a1", ORIGEN, DESTINO)

    assert (primero, segundo) == (1, 0)
    entradas = await memory.get_recent(10, agent_id="a1", channel="user", chat_id="alberto")
    assert [e.content for e in entradas] == ["dato"]
    assert "dato" in settings.resolved_digest_path(AG, "user", "alberto").read_text(
        encoding="utf-8"
    )


async def test_dos_agentes_sin_cruce(tmp_path, memory):
    uc1, h1, s1 = _armar(tmp_path, memory, "a1")
    _, h2, _ = _armar(tmp_path, memory, "a2")
    await memory.store(_entry("de a1", "a1", ORIGEN))
    await memory.store(_entry("de a2", "a2", ORIGEN))

    await uc1.reetiquetar("a1", ORIGEN, DESTINO)

    assert [
        e.content
        for e in await memory.get_recent(5, agent_id="a1", channel="user", chat_id="alberto")
    ] == ["de a1"]
    assert [
        e.content
        for e in await memory.get_recent(5, agent_id="a2", channel="telegram", chat_id="123")
    ] == ["de a2"]
    assert await memory.get_recent(5, agent_id="a2", channel="user", chat_id="alberto") == []
    assert await h1.load_identity("a1", "telegram", "123") == DESTINO
    assert await h2.load_identity("a2", "telegram", "123") is None
    assert "de a2" not in s1.resolved_digest_path("a1", "user", "alberto").read_text(
        encoding="utf-8"
    )


async def test_las_rutas_vieja_y_nueva_incluyen_al_agente(tmp_path, memory):
    uc, _, settings = _armar(tmp_path, memory, "a1")
    await memory.store(_entry("dato", "a1", ORIGEN))
    viejo = settings.resolved_digest_path("a1", "telegram", "123")
    viejo.parent.mkdir(parents=True, exist_ok=True)
    viejo.write_text("digest viejo", encoding="utf-8")
    ajeno = settings.resolved_digest_path("a2", "telegram", "123")
    ajeno.write_text("digest de a2", encoding="utf-8")

    await uc.reetiquetar("a1", ORIGEN, DESTINO)

    assert viejo.name == "a1_telegram_123.md"
    assert not viejo.exists()
    assert ajeno.read_text(encoding="utf-8") == "digest de a2", "no borra el digest de otro agente"
    assert settings.resolved_digest_path("a1", "user", "alberto").name == "a1_user_alberto.md"
    assert settings.resolved_digest_path("a1", "user", "alberto").exists()
