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


def _uc(store, relabelers, users_dir) -> RelabelLinkUseCase:
    return RelabelLinkUseCase(
        relabelers=relabelers,
        users_dir=users_dir,
        store=store,
        clock=lambda: NOW,
    )


def _md(users_dir: Path, channel: str, id_: str, text: str) -> Path:
    path = users_dir / channel / f"{id_}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


async def test_moves_users_md(store, tmp_path) -> None:
    users = tmp_path / "users"
    _md(users, "telegram", "123", "contexto de alberto")
    link = await _link(store)
    a1, a2 = _Relabeler(), _Relabeler()
    uc = _uc(store, {"a1": a1, "a2": a2}, users)

    assert await uc.execute(link) is True

    assert (users / "user" / "alberto.md").read_text(encoding="utf-8") == "contexto de alberto"
    assert not (users / "telegram" / "123.md").exists()
    assert a1.calls == [("a1", SOURCE, TARGET)]
    assert a2.calls == [("a2", SOURCE, TARGET)]
    assert await _pending(store) == []  # quedó marcado


async def test_target_exists_not_overwritten_and_logs_error(store, tmp_path, caplog) -> None:
    users = tmp_path / "users"
    source = _md(users, "telegram", "123", "viejo")
    target = _md(users, "user", "alberto", "ya había uno")
    uc = _uc(store, {"a1": _Relabeler()}, users)

    with caplog.at_level(logging.ERROR):
        await uc.execute(await _link(store))

    assert target.read_text(encoding="utf-8") == "ya había uno"
    assert source.read_text(encoding="utf-8") == "viejo"  # no se pierde
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert str(source) in errors[0] and str(target) in errors[0]
    # Un conflicto de ficheros no se arregla reintentando: el vínculo queda hecho.
    assert await _pending(store) == []


async def test_one_agent_failing_leaves_null(store, tmp_path, caplog) -> None:
    users = tmp_path / "users"
    _md(users, "telegram", "123", "ctx")
    link = await _link(store)
    ok, broken = _Relabeler(), _Relabeler(failure=True)
    uc = _uc(store, {"a1": broken, "a2": ok}, users)

    with caplog.at_level(logging.ERROR):
        assert await uc.execute(link) is False

    # Un agente roto no frena a los demás ni al movimiento del contexto…
    assert ok.calls and (users / "user" / "alberto.md").exists()
    # …pero el vínculo queda pendiente para el reintento.
    assert [(v.channel, v.external_id) for v in await _pending(store)] == [("telegram", "123")]
    assert any("a1" in r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR)


async def test_retry_completes_without_duplicating(store, tmp_path) -> None:
    users = tmp_path / "users"
    _md(users, "telegram", "123", "ctx")
    link = await _link(store)
    a1 = _Relabeler(failure=True)
    a2 = _Relabeler()
    uc = _uc(store, {"a1": a1, "a2": a2}, users)
    await uc.execute(link)
    assert await uc.retry_pending() == 0  # sigue fallando

    a1.failure = False
    assert await uc.retry_pending() == 1

    assert await _pending(store) == []
    assert (users / "user" / "alberto.md").read_text(encoding="utf-8") == "ctx"
    # Ya completo: otro reintento no hace nada.
    calls = len(a1.calls) + len(a2.calls)
    assert await uc.retry_pending() == 0
    assert len(a1.calls) + len(a2.calls) == calls


async def test_idempotent(store, tmp_path, caplog) -> None:
    users = tmp_path / "users"
    _md(users, "telegram", "123", "ctx")
    link = await _link(store)
    uc = _uc(store, {"a1": _Relabeler()}, users)

    with caplog.at_level(logging.WARNING):
        assert await uc.execute(link) is True
        assert await uc.execute(link) is True

    assert (users / "user" / "alberto.md").read_text(encoding="utf-8") == "ctx"
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


async def test_without_source_users_md_is_not_error(store, tmp_path, caplog) -> None:
    uc = _uc(store, {"a1": _Relabeler()}, tmp_path / "users")

    with caplog.at_level(logging.WARNING):
        assert await uc.execute(await _link(store)) is True

    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


@pytest.mark.parametrize(
    ("channel", "external_id"),
    [("telegram", "../x"), ("tele/gram", "1"), ("telegram", "a\\b"), ("..", "1"), ("telegram", "")],
)
async def test_path_with_separators_is_left_untouched(
    store, tmp_path, caplog, channel, external_id
) -> None:
    users = tmp_path / "users"
    outside = tmp_path / "x.md"
    outside.write_text("no tocar", encoding="utf-8")
    link = Link(channel=channel, external_id=external_id, user_id="alberto")
    uc = _uc(store, {"a1": _Relabeler()}, users)

    with caplog.at_level(logging.ERROR):
        await uc.execute(link)

    assert outside.read_text(encoding="utf-8") == "no tocar"
    assert not (users / "user" / "alberto.md").exists()
    assert any(r.levelno == logging.ERROR for r in caplog.records)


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


def _real(tmp_path: Path, memory, agent_id: str, template: str):
    settings = MemorySettings(digest_size=5, digest_template=template)
    history = SQLiteHistoryStore(
        HistoryStoreSettings(db_filename=str(tmp_path / f"h_{agent_id}.db"))
    )
    digest = DigestWriter(memory, agent_id=agent_id, settings=settings)
    return (
        RelabelIdentityUseCase(history=history, memory=memory, digest=digest, settings=settings),
        settings,
    )


async def test_digest_shared_between_agents_recovers_on_retry(store, tmp_path) -> None:
    """Dos agentes con la MISMA plantilla de digest (sin placeholder de agente).

    El reetiquetador del primer agente borra el digest de origen que el segundo aún
    lee. Si el segundo falla queda sin digest de origen, pero sus recuerdos siguen en
    el scope de origen y el reintento los mueve y regenera el digest de destino.
    """
    memory = SQLiteMemoryRepository(str(tmp_path / "mem.db"), _FakeEmbedder())
    template = str(tmp_path / "digest" / "{channel}_{chat_id}.md")
    uc_a1, settings = _real(tmp_path, memory, "a1", template)
    uc_a2, _ = _real(tmp_path, memory, "a2", template)
    await memory.store(_entry("a1 sabe del mate", "a1", SOURCE))
    await memory.store(_entry("a2 sabe del cafe", "a2", SOURCE))
    old = settings.resolved_digest_path("a1", *SOURCE)
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_text("digest viejo compartido", encoding="utf-8")

    class _A2Broken:
        fail = True

        async def relabel(self, agent_id, source, target) -> int:
            if self.fail:
                raise RuntimeError("a2 caído")
            return await uc_a2.relabel(agent_id, source, target)

    a2 = _A2Broken()
    link = await _link(store)
    uc = _uc(store, {"a1": uc_a1, "a2": a2}, tmp_path / "users")

    assert await uc.execute(link) is False
    # a1 borró el digest de origen compartido: a2 (aún sin reetiquetar) no lo tiene.
    assert not old.exists()
    assert await memory.get_recent(5, agent_id="a2", channel="telegram", chat_id="123")

    a2.fail = False
    assert await uc.retry_pending() == 1

    assert await memory.get_recent(5, agent_id="a2", channel="user", chat_id="alberto")
    assert not await memory.get_recent(5, agent_id="a2", channel="telegram", chat_id="123")
    assert settings.resolved_digest_path("a1", *TARGET).exists()


async def test_late_in_flight_consolidation_memory_recovers_by_rerunning(store, tmp_path) -> None:
    """Una consolidación en vuelo escribe bajo el scope viejo DESPUÉS del reetiquetado.

    ``retry_pending`` no lo ve (el vínculo ya está marcado), pero ``execute``
    es idempotente: volver a correrlo sobre el vínculo mueve el recuerdo tardío.
    """
    memory = SQLiteMemoryRepository(str(tmp_path / "mem.db"), _FakeEmbedder())
    uc_a1, _ = _real(tmp_path, memory, "a1", str(tmp_path / "d" / "{channel}_{chat_id}.md"))
    link = await _link(store)
    uc = _uc(store, {"a1": uc_a1}, tmp_path / "users")
    assert await uc.execute(link) is True

    await memory.store(_entry("llegó tarde", "a1", SOURCE))  # consolidación en vuelo
    assert await uc.retry_pending() == 0  # no hay pendientes: no se entera
    assert await memory.get_recent(5, agent_id="a1", channel="telegram", chat_id="123")

    assert await uc.execute(link) is True  # re-ejecución manual / barrido

    assert not await memory.get_recent(5, agent_id="a1", channel="telegram", chat_id="123")
    assert await memory.get_recent(5, agent_id="a1", channel="user", chat_id="alberto")
