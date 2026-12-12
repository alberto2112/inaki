"""``DELETE /v1/sessions/{id}``: 409 sin consolidar, consolidar o no, turno en curso y todo lo
que el borrado se lleva (historial, ficheros, eventos, leídos) y lo que deja (identidad)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from inaki.channels.gateway.sessions import SqliteSessions
from inaki.shared.errors import ConsolidationError
from inaki.shared.identity import IdentityScope
from inaki.shared.message import Message, Role
from tests.channels.gateway.factory import LUIS, Env, build
from tests.conftest import FakeIdentityGate


@pytest.fixture
async def env(tmp_path: Path, fake_identity_gate: FakeIdentityGate) -> AsyncIterator[Env]:
    async with build(tmp_path, fake_identity_gate, delete_wait=0.3) as e:
        yield e


async def _populate(e: Env, sid: str, user: str = "marta") -> None:
    """Deja en la sesión: historial, identidad, leído y un evento durable."""
    await e.history.append(
        "dev", Message(role=Role.USER, content="hola"), channel="gateway", chat_id=sid
    )
    await e.history.save_identity("dev", IdentityScope("gateway", sid), IdentityScope("user", user))
    sessions: SqliteSessions = e.app.state.sessions
    from datetime import datetime, timezone

    await sessions.add_event(
        user,
        "message.created",
        {"session_id": sid, "message": {"content": "secreto"}},
        datetime.now(timezone.utc),
    )
    await sessions.mark_read(user, sid, 1)


# --- el 409 y los modos de consolidar ----------------------------------------------


async def test_with_pending_and_without_param_is_409_and_deletes_nothing(env: Env) -> None:
    sid = await env.create_session()
    await _populate(env, sid)
    env.consolidator.pending_count = 3

    r = await env.delete(sid)

    assert r.status_code == 409
    body = r.json()
    assert body["error"] == "sin_consolidar"
    assert body["pendientes"] == 3
    assert body["detalle"]
    assert env.consolidator.queried == [IdentityScope("gateway", sid)]
    assert env.consolidator.consolidated == []
    assert env.history_rows(sid) == 1
    assert await env.app.state.sessions.get("marta", sid) is not None


async def test_without_pending_and_without_param_deletes(env: Env) -> None:
    sid = await env.create_session()
    await _populate(env, sid)

    r = await env.delete(sid)

    assert r.status_code == 200
    assert r.json() == {"session_id": sid, "consolidado": False}
    assert await env.app.state.sessions.get("marta", sid) is None
    assert env.consolidator.consolidated == []


async def test_consolidate_if_consolidates_that_conversation_and_after_deletes(
    env: Env,
) -> None:
    sid = await env.create_session()
    await _populate(env, sid)
    env.consolidator.pending_count = 2

    r = await env.delete(sid, "si")

    assert r.status_code == 200
    assert r.json() == {"session_id": sid, "consolidado": True}
    assert env.consolidator.consolidated == [IdentityScope("gateway", sid)]
    assert env.history_rows(sid) == 0
    assert await env.app.state.sessions.get("marta", sid) is None


async def test_if_consolidation_fails_nothing_is_deleted(env: Env) -> None:
    sid = await env.create_session()
    await _populate(env, sid)
    env.consolidator.pending_count = 2
    env.consolidator.error = ConsolidationError("clave-secreta-del-provider")

    r = await env.delete(sid, "si")

    assert r.status_code == 502
    assert r.json()["error"] == "consolidacion_fallida"
    assert "clave-secreta" not in r.text  # nunca str(exc)
    assert env.history_rows(sid) == 1
    assert await env.app.state.sessions.get("marta", sid) is not None
    assert env.query(env.db_gateway, "SELECT COUNT(*) FROM leidos")[0][0] == 1


async def test_consolidate_does_not_delete_without_consolidate_even_if_there_are_pending(
    env: Env,
) -> None:
    sid = await env.create_session()
    await _populate(env, sid)
    env.consolidator.pending_count = 5

    r = await env.delete(sid, "no")

    assert r.status_code == 200
    assert r.json() == {"session_id": sid, "consolidado": False}
    assert env.consolidator.consolidated == []
    assert env.consolidator.queried == []  # ni siquiera pregunta
    assert await env.app.state.sessions.get("marta", sid) is None


async def test_value_consolidate_invalid_is_422(env: Env) -> None:
    sid = await env.create_session()
    r = await env.delete(sid, "quizas")
    assert r.status_code == 422
    assert await env.app.state.sessions.get("marta", sid) is not None


async def test_delete_requires_bearer_and_foreign_is_404(env: Env) -> None:
    sid = await env.create_session()

    without = await env.http.delete(f"/v1/sessions/{sid}")
    other_one = await env.delete(sid, headers=env.headers_luis)
    nonexistent = await env.delete("no-existe")

    assert without.status_code == 401
    assert other_one.status_code == 404
    assert other_one.json()["error"] == "sesion_no_encontrada"
    assert nonexistent.status_code == 404
    assert await env.app.state.sessions.get("marta", sid) is not None
    assert env.consolidator.queried == []


# --- turno en curso -------------------------------------------------------------------


async def test_turn_in_progress_cancels_and_wait_before_delete(
    env: Env,
) -> None:
    sid = await env.create_session()
    env.run_agent.wait = asyncio.Event()
    assert (await env.send(sid)).status_code == 202
    await env.run_agent.has_started.wait()

    r = await env.delete(sid, "no")

    assert r.status_code == 200
    assert env.registry.cancelled == [("dev", "gateway", sid)]
    assert not env.app.state.turns.working("dev", sid)
    assert env.history_rows(sid) == 0
    assert await env.app.state.sessions.get("marta", sid) is None


async def test_consolidation_runs_after_that_turn_finished(env: Env) -> None:
    sid = await env.create_session()
    env.run_agent.wait = asyncio.Event()
    await env.send(sid)
    await env.run_agent.has_started.wait()
    env.consolidator.pending_count = 1
    seen: list[bool] = []
    original = env.consolidator.execute

    async def spy_on(conversation: IdentityScope | None = None) -> str:
        seen.append(env.app.state.turns.working("dev", sid))
        return await original(conversation)

    env.consolidator.execute = spy_on  # type: ignore[method-assign]

    r = await env.delete(sid, "si")

    assert r.status_code == 200
    assert seen == [False]


async def test_turn_that_does_not_end_is_409_and_deletes_nothing(env: Env) -> None:
    sid = await env.create_session()
    env.registry.releases = False
    env.run_agent.wait = asyncio.Event()
    await env.send(sid)
    await env.run_agent.has_started.wait()
    env.consolidator.pending_count = 1

    r = await env.delete(sid, "si")

    assert r.status_code == 409
    assert r.json()["error"] == "turno_en_curso"
    assert env.consolidator.consolidated == []  # ni consolidó: no hay borrado a medias
    assert await env.app.state.sessions.get("marta", sid) is not None
    assert env.history_rows(sid) >= 1
    env.run_agent.wait.set()
    await env.wait_for()


# --- lo que se lleva y lo que deja ------------------------------------------------------


async def test_deletes_history_but_leaves_identity_conversation(
    env: Env,
) -> None:
    sid = await env.create_session()
    await _populate(env, sid)

    assert (await env.delete(sid)).status_code == 200

    assert env.history_rows(sid) == 0
    assert await env.history.load_identity("dev", "gateway", sid) == IdentityScope("user", "marta")


async def test_deletes_files_and_only_unlinks_disk_no_shared(
    env: Env,
) -> None:
    file_store = env.app.state.file_store
    s1 = await env.create_session()
    s2 = await env.create_session()
    s3 = await env.create_session(env.headers_luis)
    ws = str(env.workspace)

    async def save(sid: str, user: str, data: bytes, name: str):
        return await file_store.save(
            workspace=ws,
            user_id=user,
            session_id=sid,
            agent_id="dev",
            name=name,
            mime="text/plain",
            data=data,
        )

    own = await save(s1, "marta", b"solo de s1", "a.txt")
    shared_session = await save(s1, "marta", b"en s1 y s2", "b.txt")
    await save(s2, "marta", b"en s1 y s2", "b.txt")
    shared_user = await save(s1, "marta", b"de marta y luis", "c.txt")
    foreign = await save(s3, "luis", b"de marta y luis", "c.txt")

    r = await env.delete(s1)

    assert r.status_code == 200
    assert env.query(env.db_gateway, "SELECT COUNT(*) FROM ficheros WHERE session_id = ?", s1) == [
        (0,)
    ]
    assert not Path(own.path).exists()
    assert Path(shared_session.path).exists()
    assert Path(shared_user.path).exists()
    assert await file_store.files.get(foreign.file_id) is not None
    assert await file_store.files.get(shared_user.file_id) is None


async def test_does_not_delete_file_outside_directory_channel(env: Env, tmp_path: Path) -> None:
    from datetime import datetime, timezone

    from inaki.channels.gateway.files import File

    sid = await env.create_session()
    outside = tmp_path / "importante.txt"
    outside.write_text("no me toques")
    target_link = env.workspace / "gateway"
    target_link.mkdir(exist_ok=True)
    link = target_link / "enlace.txt"
    link.symlink_to(outside)
    files = env.app.state.files
    for path, fid in ((outside, "f1"), (link, "f2")):
        await files.register(
            File(
                file_id=fid,
                user_id="marta",
                session_id=sid,
                agent_id="dev",
                path=str(path),
                name="x",
                mime="text/plain",
                sha256="0",
                size=1,
                created=datetime.now(timezone.utc),
            )
        )

    r = await env.delete(sid)

    assert r.status_code == 200
    assert outside.exists()
    assert link.is_symlink()
    assert await files.get("f1") is None  # la fila sí se va


async def test_deletes_events_and_read_that_session_and_leaves_rest(
    env: Env,
) -> None:
    s1 = await env.create_session()
    s2 = await env.create_session()
    await _populate(env, s1)
    await _populate(env, s2)

    assert (await env.delete(s1)).status_code == 200

    sessions: SqliteSessions = env.app.state.sessions
    events = await sessions.events_since("marta", 0)

    def make_for(sid: str) -> list[str]:
        return [
            e.kind
            for e in events
            if sid
            in (e.payload.get("session_id"), (e.payload.get("session") or {}).get("session_id"))
        ]

    assert make_for(s1) == ["session.deleted"]  # ni message.created ni session.created
    assert "message.created" in make_for(s2) and "session.created" in make_for(s2)
    assert "secreto" not in str([e.payload for e in events if e.payload.get("session_id") == s1])
    read_markers = env.query(env.db_gateway, "SELECT session_id FROM leidos")
    assert read_markers == [(s2,)]


async def test_publishes_session_deleted_durable(env: Env) -> None:
    sid = await env.create_session()
    env.events.clear()

    await env.delete(sid)

    assert ("session.deleted", {"session_id": sid}) in env.events
    saved = await env.app.state.sessions.events_since("marta", 0)
    assert [e.payload for e in saved if e.kind == "session.deleted"] == [{"session_id": sid}]


async def test_inbox_can_delete_and_recreates_in_next_listing(
    env: Env,
) -> None:
    r = await env.http.get("/v1/sessions", headers=env.headers)
    inbox = next(
        s for s in r.json()["sesiones"] if s["tipo"] == "bandeja" and s["agent_id"] == "dev"
    )

    deletion = await env.delete(inbox["session_id"])
    assert deletion.status_code == 200

    other = await env.http.get("/v1/sessions", headers=env.headers)
    new = [s for s in other.json()["sesiones"] if s["tipo"] == "bandeja" and s["agent_id"] == "dev"]
    assert len(new) == 1
    assert new[0]["session_id"] != inbox["session_id"]


async def test_guest_deletes_its_session_but_no_marta(
    env: Env,
) -> None:
    marta_own = await env.create_session()
    luis_own = await env.create_session(env.headers_luis)

    assert (await env.delete(marta_own, headers=env.headers_luis)).status_code == 404
    assert (await env.delete(luis_own, headers=env.headers_luis)).status_code == 200
    assert LUIS.user_id == "luis"
    assert await env.app.state.sessions.get("marta", marta_own) is not None
