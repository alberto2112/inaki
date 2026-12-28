"""``SessionAdmin``: the operator's view of every gateway session (behind ``inaki sessions``)."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from inaki.channels.gateway.hub import EventHub
from inaki.channels.gateway.session_admin import (
    AmbiguousSessionError,
    SessionAdmin,
    UnknownSessionError,
)
from inaki.channels.gateway.sessions import PERSISTENT_TYPE, SqliteSessions
from inaki.channels.gateway.wiring import build_session_admin
from inaki.memory.adapters.sqlite_history_store import SQLiteHistoryStore
from inaki.shared.message import Message, MessageOrigin, Role

T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)
A = "01a27d801c1c80efd3b1165c9371"
B = "01a27d80ffff80efd3b1165c9371"
C = "01a2bb8541c180efd3b1165c9371"


@pytest.fixture
async def sessions(tmp_path: Path) -> SqliteSessions:
    repo = SqliteSessions(tmp_path / "gateway.db")
    rows = [(A, "marta", "Clonación de discos"), (B, "marta", None), (C, "luis", "Recetas 100%")]
    for i, (sid, user, title) in enumerate(rows):
        await repo.create(user, "dev", PERSISTENT_TYPE, title, T0 + timedelta(hours=i), sid)
    return repo


def _admin(tmp_path: Path, histories: Mapping[str, Any] | None = None) -> SessionAdmin:
    return build_session_admin(tmp_path / "gateway.db", histories or {}, retention_hours=72)


async def _say(
    history: SQLiteHistoryStore,
    sid: str,
    content: str,
    role: Role = Role.USER,
    origin: MessageOrigin | None = None,
) -> None:
    await history.append(
        "dev", Message(role=role, content=content, origin=origin), channel="gateway", chat_id=sid
    )


async def _receive(sessions: SqliteSessions, user: str, sid: str) -> None:
    await sessions.add_event(user, "message.created", {"session_id": sid, "message": {}}, T0)


async def test_list_covers_every_user_newest_first(sessions, tmp_path: Path) -> None:
    page = await _admin(tmp_path).list_items(limit=20)

    assert [r.session.session_id for r in page.rows] == [C, B, A]
    assert page.total == 3


async def test_list_filters_before_the_limit(sessions, tmp_path: Path) -> None:
    await _receive(sessions, "marta", A)
    await _receive(sessions, "marta", B)
    await _receive(sessions, "luis", C)

    page = await _admin(tmp_path).list_items(user_id="marta", unread_only=True, limit=1)

    assert [(r.session.session_id, r.unread) for r in page.rows] == [(B, 1)]
    assert page.total == 2


async def test_list_unread_leaves_out_read_sessions(sessions, tmp_path: Path) -> None:
    await sessions.mark_unread("luis", C)

    page = await _admin(tmp_path).list_items(unread_only=True, limit=20)

    assert [r.session.session_id for r in page.rows] == [C]


async def test_mark_accepts_full_ids_and_prefixes_once_each(sessions, tmp_path: Path) -> None:
    results = await _admin(tmp_path).mark([A, "01A2BB854", A[:12]], unread=True)

    assert [(r.session.session_id, r.changed) for r in results] == [(A, True), (C, True)]
    assert await sessions.unread_items("marta") == {A: 1}
    assert await sessions.unread_items("luis") == {C: 1}


async def test_mark_changes_nothing_when_one_id_fails(sessions, tmp_path: Path) -> None:
    admin = _admin(tmp_path)

    with pytest.raises(UnknownSessionError):
        await admin.mark([A, "ffff"], unread=True)
    with pytest.raises(AmbiguousSessionError) as exc:
        await admin.mark([C, "01a27d80"], unread=True)

    assert {s.session_id for s in exc.value.candidates} == {A, B}
    assert await sessions.unread_items("marta") == {}
    assert await sessions.unread_items("luis") == {}
    assert await sessions.last_seq("marta") == 0


@pytest.mark.parametrize("bad", ["", "%", "_", "zz", "01a2-"])
async def test_an_id_that_is_not_hex_never_matches(sessions, tmp_path: Path, bad: str) -> None:
    with pytest.raises(UnknownSessionError):
        await _admin(tmp_path).mark([bad], unread=True)


async def test_mark_emits_one_event_per_real_change(sessions, tmp_path: Path) -> None:
    await _receive(sessions, "marta", A)
    admin = _admin(tmp_path)

    assert not (await admin.mark([A], unread=True))[0].changed  # it already had one unread
    assert (await admin.mark([A], unread=False))[0].changed
    assert not (await admin.mark([A], unread=False))[0].changed

    assert await sessions.unread_items("marta") == {}
    events = [e for e in await sessions.events_since("marta", 0) if e.kind == "unread.changed"]
    assert [e.payload for e in events] == [{"session_id": A, "no_leidos": 0}]


async def test_a_reconnecting_app_replays_the_mark(sessions, tmp_path: Path) -> None:
    await _receive(sessions, "marta", A)
    last = await sessions.last_seq("marta")
    await _admin(tmp_path).mark([A], unread=False)

    async def current() -> bool:
        return True

    stream = EventHub(sessions, retention_hours=72).open_stream("marta", last, current, 20)
    chunk = await anext(stream)
    await stream.aclose()

    assert "event: unread.changed" in chunk
    assert A in chunk


@pytest.mark.parametrize("text", ["clonación", "CLONACION", "de discos"])
async def test_find_by_title_ignores_case_and_accents(sessions, history, tmp_path, text) -> None:
    result = await _admin(tmp_path, {"dev": history}).find(text, limit=20)

    assert [(r.session.session_id, r.excerpt) for r in result.rows] == [(A, None)]
    assert result.unsearched_agents == ()


async def test_find_treats_wildcards_literally(sessions, history, tmp_path: Path) -> None:
    result = await _admin(tmp_path, {"dev": history}).find("%", limit=20)

    assert [r.session.session_id for r in result.rows] == [C]


async def test_find_by_message_shows_the_newest_match(sessions, history, tmp_path: Path) -> None:
    await _say(history, B, "primera CLONACIÓN")
    await _say(history, B, "x" * 300 + " la última Clonación\nquedó bien " + "y" * 300)
    await _say(history, B, "otra cosa")

    result = await _admin(tmp_path, {"dev": history}).find("clonacion", limit=20)

    assert [r.session.session_id for r in result.rows] == [B, A]
    excerpt = result.rows[0].excerpt
    assert excerpt is not None
    assert "la última Clonación quedó bien" in excerpt
    assert excerpt.startswith("…") and excerpt.endswith("…")
    assert len(excerpt) < 200


async def test_find_reaches_messages_beyond_the_first_page(
    sessions, history, tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr("inaki.channels.gateway.session_admin.PAGE_SIZE", 2)
    await _say(history, B, "aguja")
    for i in range(5):
        await _say(history, B, f"paja {i}")

    result = await _admin(tmp_path, {"dev": history}).find("aguja", limit=20)

    assert [r.session.session_id for r in result.rows] == [B]


async def test_find_skips_what_the_app_does_not_show(sessions, history, tmp_path: Path) -> None:
    await _say(history, B, "aguja", role=Role.TOOL)
    await _say(history, B, "aguja", origin=MessageOrigin.SCHEDULER)

    assert (await _admin(tmp_path, {"dev": history}).find("aguja", limit=20)).rows == ()


async def test_find_filters_by_user_and_counts_before_the_limit(
    sessions, history, tmp_path: Path
) -> None:
    for sid in (A, B, C):
        await _say(history, sid, "aguja")

    result = await _admin(tmp_path, {"dev": history}).find("aguja", user_id="marta", limit=1)

    assert [r.session.session_id for r in result.rows] == [B]
    assert result.total == 2


async def test_find_names_the_agents_it_could_not_search(sessions, tmp_path: Path) -> None:
    broken = AsyncMock()
    broken.load_page.side_effect = sqlite3.OperationalError("database is locked")

    for histories in ({}, {"dev": broken}):
        result = await _admin(tmp_path, histories).find("clonacion", limit=20)
        assert [r.session.session_id for r in result.rows] == [A]  # the title still matches
        assert result.unsearched_agents == ("dev",)


async def test_show_returns_the_last_visible_messages_in_order(
    sessions, history, tmp_path: Path
) -> None:
    await _say(history, A, "uno")
    await _say(history, A, "dos", role=Role.ASSISTANT)
    await _say(history, A, "salida", role=Role.TOOL)
    await _say(history, A, "tarea", origin=MessageOrigin.SCHEDULER)
    await _say(history, A, "tres")
    await _say(history, B, "ajeno")

    detail = await _admin(tmp_path, {"dev": history}).show(A[:12], limit=2)

    assert detail.row.session.session_id == A
    assert detail.messages is not None
    assert [m.content for _, m in detail.messages] == ["dos", "tres"]
    assert detail.truncated is True


async def test_show_without_history_is_not_an_empty_conversation(sessions, tmp_path) -> None:
    assert (await _admin(tmp_path).show(A, limit=5)).messages is None
