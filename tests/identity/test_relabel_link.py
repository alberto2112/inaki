"""Tests de ``RelabelLinkUseCase`` — ISM-8 (d), ISM-9, CI-3."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from inaki.identity.adapters.sqlite_identity_store import SqliteIdentityStore
from inaki.identity.domain.token import TokenOrigin, RegistrationToken, generate_token
from inaki.identity.domain.user import User, Link
from inaki.identity.settings import IdentitySettings
from inaki.identity.use_cases.relabel import RelabelLinkUseCase
from inaki.kernel.domain.agent_settings import MemorySettings
from inaki.kernel.domain.identity import UserRole
from inaki.kernel.domain.memory import MemoryEntry
from inaki.memory.adapters.sqlite_history_store import HistoryStoreSettings, SQLiteHistoryStore
from inaki.memory.adapters.sqlite_memory_repo import SQLiteMemoryRepository
from inaki.memory.use_cases.digest import DigestWriter
from inaki.memory.use_cases.relabel_identity import RelabelIdentityUseCase
from inaki.shared.identity import IdentityScope

NOW = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
SOURCE = IdentityScope("telegram", "123")
TARGET = IdentityScope("user", "alberto")


class _Relabeler:
    """Implementa ``IIdentityRelabeler`` registrando las llamadas."""

    def __init__(self, failure: bool = False) -> None:
        self.calls: list[tuple[str, IdentityScope, IdentityScope]] = []
        self.failure = failure

    async def relabel(self, agent_id: str, source: IdentityScope, target: IdentityScope) -> int:
        self.calls.append((agent_id, source, target))
        if self.failure:
            raise RuntimeError("memoria caída")
        return 0


@pytest.fixture
def store(tmp_path: Path) -> SqliteIdentityStore:
    return SqliteIdentityStore(IdentitySettings(db_filename=str(tmp_path / "identity.db")))


async def _link(store: SqliteIdentityStore, channel="telegram", external_id="123") -> Link:
    await store.create_user(
        User(id="alberto", name="Alberto", role=UserRole.OPERATOR, created_at=NOW)
    )
    generated = generate_token()
    await store.issue_token(
        RegistrationToken(
            sha256=generated.sha256,
            user_id="alberto",
            source=TokenOrigin.INVITATION,
            created_at=NOW,
            expires=NOW + timedelta(hours=24),
        )
    )
    _, link = await store.redeem_atomic(generated.sha256, channel, external_id, "x", NOW)
    return link


def _pending(store):
    return store.list_pending_relabel()


def _uc(store, relabelers) -> RelabelLinkUseCase:
    return RelabelLinkUseCase(relabelers=relabelers, store=store, clock=lambda: NOW)


async def test_calls_every_agent_relabeler_and_marks_the_link(store) -> None:
    link = await _link(store)
    a1, a2 = _Relabeler(), _Relabeler()
    uc = _uc(store, {"a1": a1, "a2": a2})

    assert await uc.execute(link) is True

    assert a1.calls == [("a1", SOURCE, TARGET)]
    assert a2.calls == [("a2", SOURCE, TARGET)]
    assert await _pending(store) == []  # quedó marcado


async def test_does_not_touch_the_filesystem(store, tmp_path, monkeypatch) -> None:
    """La memoria caliente vive en la carpeta del agente por identidad: el reetiquetado
    ya no mueve ningún fichero (``user-data-layout``)."""
    monkeypatch.chdir(tmp_path)
    uc = _uc(store, {"a1": _Relabeler()})

    assert await uc.execute(await _link(store)) is True

    assert [p for p in tmp_path.iterdir() if p.suffix != ".db"] == []


async def test_one_agent_failing_leaves_null(store, caplog) -> None:
    link = await _link(store)
    ok, broken = _Relabeler(), _Relabeler(failure=True)
    uc = _uc(store, {"a1": broken, "a2": ok})

    with caplog.at_level(logging.ERROR):
        assert await uc.execute(link) is False

    # Un agente roto no frena a los demás…
    assert ok.calls
    # …pero el vínculo queda pendiente para el reintento.
    assert [(v.channel, v.external_id) for v in await _pending(store)] == [("telegram", "123")]
    assert any("a1" in r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR)


async def test_retry_completes_without_duplicating(store) -> None:
    link = await _link(store)
    a1 = _Relabeler(failure=True)
    a2 = _Relabeler()
    uc = _uc(store, {"a1": a1, "a2": a2})
    await uc.execute(link)
    assert await uc.retry_pending() == 0  # sigue fallando

    a1.failure = False
    assert await uc.retry_pending() == 1

    assert await _pending(store) == []
    # Ya completo: otro reintento no hace nada.
    calls = len(a1.calls) + len(a2.calls)
    assert await uc.retry_pending() == 0
    assert len(a1.calls) + len(a2.calls) == calls


async def test_idempotent(store, caplog) -> None:
    link = await _link(store)
    uc = _uc(store, {"a1": _Relabeler()})

    with caplog.at_level(logging.WARNING):
        assert await uc.execute(link) is True
        assert await uc.execute(link) is True

    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


# ── riesgos de la revisión adversarial de PR1 (SQLite real, un relabeler por agente) ──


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


def _real(tmp_path: Path, memory, agent_id: str):
    """Reetiquetador real de UN agente, con su carpeta ``agents/main/<id>/``."""
    settings = MemorySettings(digest_size=5, agent_dir=str(tmp_path / "agents" / "main" / agent_id))
    history = SQLiteHistoryStore(
        HistoryStoreSettings(db_filename=str(tmp_path / f"h_{agent_id}.db"))
    )
    digest = DigestWriter(memory, agent_id=agent_id, settings=settings)
    return (
        RelabelIdentityUseCase(history=history, memory=memory, digest=digest, settings=settings),
        settings,
    )


async def test_failing_agent_recovers_on_retry_and_digests_stay_per_agent(store, tmp_path) -> None:
    """a1 reetiqueta y mueve SU digest; a2 falla y conserva el suyo hasta que el reintento
    lo mueve. Cada agente trabaja en su carpeta: uno no toca el digest del otro."""
    memory = SQLiteMemoryRepository(str(tmp_path / "mem.db"), _FakeEmbedder())
    uc_a1, s1 = _real(tmp_path, memory, "a1")
    uc_a2, s2 = _real(tmp_path, memory, "a2")
    await memory.store(_entry("a1 sabe del mate", "a1", SOURCE))
    await memory.store(_entry("a2 sabe del cafe", "a2", SOURCE))
    old1 = s1.digest_file(SOURCE)
    old2 = s2.digest_file(SOURCE)
    for old, text in ((old1, "digest viejo de a1"), (old2, "digest viejo de a2")):
        old.parent.mkdir(parents=True, exist_ok=True)
        old.write_text(text, encoding="utf-8")

    class _A2Broken:
        fail = True

        async def relabel(self, agent_id, source, target) -> int:
            if self.fail:
                raise RuntimeError("a2 caído")
            return await uc_a2.relabel(agent_id, source, target)

    a2 = _A2Broken()
    link = await _link(store)
    uc = _uc(store, {"a1": uc_a1, "a2": a2})

    assert await uc.execute(link) is False
    # a1 movió y borró SU digest viejo; el de a2 sigue donde estaba.
    assert not old1.exists()
    assert s1.digest_file(TARGET).exists()
    assert old2.read_text(encoding="utf-8") == "digest viejo de a2"
    assert await memory.get_recent(5, agent_id="a2", channel="telegram", chat_id="123")

    a2.fail = False
    assert await uc.retry_pending() == 1

    assert await memory.get_recent(5, agent_id="a2", channel="user", chat_id="alberto")
    assert not await memory.get_recent(5, agent_id="a2", channel="telegram", chat_id="123")
    assert not old2.exists()
    assert "a2 sabe del cafe" in s2.digest_file(TARGET).read_text(encoding="utf-8")
    assert "a1 sabe del mate" in s1.digest_file(TARGET).read_text(encoding="utf-8")


async def test_late_in_flight_consolidation_memory_recovers_by_rerunning(store, tmp_path) -> None:
    """Una consolidación en vuelo escribe bajo el scope viejo DESPUÉS del reetiquetado.

    ``retry_pending`` no lo ve (el vínculo ya está marcado), pero ``execute``
    es idempotente: volver a correrlo sobre el vínculo mueve el recuerdo tardío.
    """
    memory = SQLiteMemoryRepository(str(tmp_path / "mem.db"), _FakeEmbedder())
    uc_a1, _ = _real(tmp_path, memory, "a1")
    link = await _link(store)
    uc = _uc(store, {"a1": uc_a1})
    assert await uc.execute(link) is True

    await memory.store(_entry("llegó tarde", "a1", SOURCE))  # consolidación en vuelo
    assert await uc.retry_pending() == 0  # no hay pendientes: no se entera
    assert await memory.get_recent(5, agent_id="a1", channel="telegram", chat_id="123")

    assert await uc.execute(link) is True  # re-ejecución manual / barrido

    assert not await memory.get_recent(5, agent_id="a1", channel="telegram", chat_id="123")
    assert await memory.get_recent(5, agent_id="a1", channel="user", chat_id="alberto")
