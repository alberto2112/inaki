"""``POST /v1/sessions/{id}/messages`` with ``rebobinar_desde``: erase from a user message
on (history, files, durable events), publish ``messages.truncated`` and run a new turn."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import pytest

from inaki.channels.gateway.files import File
from inaki.kernel.domain.conversation_state import ConversationState
from inaki.shared.message import Message, Role
from tests.channels.gateway.factory import Env, build
from tests.conftest import FakeIdentityGate


@pytest.fixture
async def env(tmp_path: Path, fake_identity_gate: FakeIdentityGate) -> AsyncIterator[Env]:
    async with build(tmp_path, fake_identity_gate, delete_wait=0.3) as e:
        yield e


@dataclass
class Seeded:
    sid: str
    u1: int
    a1: int
    u2: int
    a2: int
    file_u1: Path
    file_u2: Path


async def _row(e: Env, sid: str, role: Role, text: str) -> int:
    row_id = await e.history.append(
        "dev", Message(role=role, content=text), channel="gateway", chat_id=sid
    )
    assert row_id is not None
    return row_id


async def _event(e: Env, sid: str, row_id: int | None, text: str) -> int:
    return int(
        await e.app.state.sessions.add_event(
            "marta",
            "message.created",
            {"session_id": sid, "message": {"id": row_id, "content": text}},
            datetime.now(timezone.utc),
        )
    )


async def _file(e: Env, sid: str, file_id: str, row_id: int) -> Path:
    directory = e.workspace / "gateway"
    directory.mkdir(parents=True, exist_ok=True)
    path = (directory / f"{file_id}.txt").resolve()
    path.write_text(file_id)
    await e.app.state.files.register(
        File(
            file_id=file_id,
            user_id="marta",
            session_id=sid,
            agent_id="dev",
            path=str(path),
            name=path.name,
            mime="text/plain",
            sha256=file_id,
            size=1,
            created=datetime.now(timezone.utc),
            message_id=row_id,
        )
    )
    return path


async def _seed(e: Env, sid: str | None = None) -> Seeded:
    sid = sid or await e.create_session()
    u1 = await _row(e, sid, Role.USER, "one")
    a1 = await _row(e, sid, Role.ASSISTANT, "reply one")
    u2 = await _row(e, sid, Role.USER, "two")
    a2 = await _row(e, sid, Role.ASSISTANT, "reply two")
    for row_id, text in ((u1, "one"), (a1, "reply one"), (u2, "two"), (a2, "reply two")):
        await _event(e, sid, row_id, text)
    await _event(e, sid, None, "echo without id")  # the live echo of a text turn
    return Seeded(
        sid,
        u1,
        a1,
        u2,
        a2,
        await _file(e, sid, f"f-u1-{sid}", u1),
        await _file(e, sid, f"f-u2-{sid}", u2),
    )


def _ids(e: Env, sid: str) -> list[int]:
    return [
        r[0]
        for r in e.query(e.db_history, "SELECT id FROM history WHERE chat_id = ? ORDER BY id", sid)
    ]


def _events(e: Env, sid: str) -> list[str]:
    rows = e.query(
        e.db_gateway,
        "SELECT json_extract(payload, '$.message.content') FROM eventos "
        "WHERE tipo = 'message.created' AND json_extract(payload, '$.session_id') = ? "
        "ORDER BY seq",
        sid,
    )
    return [r[0] for r in rows]


def _file_ids(e: Env, sid: str) -> list[str]:
    return [
        r[0]
        for r in e.query(
            e.db_gateway,
            "SELECT file_id FROM ficheros WHERE session_id = ? ORDER BY file_id",
            sid,
        )
    ]


async def _rewind(e: Env, sid: str, desde: object, text: str = "dos editado"):
    return await e.http.post(
        f"/v1/sessions/{sid}/messages",
        json={"texto": text, "rebobinar_desde": desde},
        headers=e.headers,
    )


# --- the rewind ---------------------------------------------------------------------


async def test_json_rewind_erases_from_the_message_on_and_runs_a_new_turn(env: Env) -> None:
    s = await _seed(env)

    r = await _rewind(env, s.sid, s.u2)
    await env.wait_for()

    assert r.status_code == 202
    assert r.json()["estado"] == "iniciado"
    contents = [m.content for m in await env.history.load("dev", channel="gateway", chat_id=s.sid)]
    assert contents == ["one", "reply one", "dos editado", "hola humano"]
    assert _ids(env, s.sid)[:2] == [s.u1, s.a1]
    assert s.u2 not in _ids(env, s.sid) and s.a2 not in _ids(env, s.sid)


async def test_multipart_rewind_erases_and_runs_a_new_turn(env: Env) -> None:
    s = await _seed(env)

    r = await env.http.post(
        f"/v1/sessions/{s.sid}/messages",
        files=[("texto", (None, "dos editado")), ("rebobinar_desde", (None, str(s.u2)))],
        headers=env.headers,
    )
    await env.wait_for()

    assert r.status_code == 202
    contents = [m.content for m in await env.history.load("dev", channel="gateway", chat_id=s.sid)]
    assert contents == ["one", "reply one", "dos editado", "hola humano"]


async def test_rewind_erases_files_rows_and_disk_from_the_message_on(env: Env) -> None:
    s = await _seed(env)

    r = await _rewind(env, s.sid, s.u2)
    await env.wait_for()

    assert r.status_code == 202
    assert _file_ids(env, s.sid) == [f"f-u1-{s.sid}"]
    assert s.file_u1.exists()
    assert not s.file_u2.exists()


async def test_rewind_purges_message_events_from_the_message_on_including_id_less_echo(
    env: Env,
) -> None:
    s = await _seed(env)

    r = await _rewind(env, s.sid, s.u2)
    await env.wait_for()

    assert r.status_code == 202
    remaining = _events(env, s.sid)
    assert remaining[:2] == ["one", "reply one"]
    assert "two" not in remaining
    assert "reply two" not in remaining
    assert "echo without id" not in remaining


async def test_rewind_from_the_first_message_purges_every_event(env: Env) -> None:
    s = await _seed(env)

    r = await _rewind(env, s.sid, s.u1)
    await env.wait_for()

    assert r.status_code == 202
    remaining = _events(env, s.sid)
    assert "one" not in remaining and "reply one" not in remaining
    assert "echo without id" not in remaining


async def test_rewind_keeps_events_of_other_sessions(env: Env) -> None:
    s = await _seed(env)
    other = await _seed(env)

    await _rewind(env, s.sid, s.u2)
    await env.wait_for()

    assert _events(env, other.sid) == [
        "one",
        "reply one",
        "two",
        "reply two",
        "echo without id",
    ]
    assert len(_ids(env, other.sid)) == 4
    assert len(_file_ids(env, other.sid)) == 2
    assert other.file_u1.exists() and other.file_u2.exists()


async def test_rewind_publishes_durable_messages_truncated_before_the_turn(env: Env) -> None:
    s = await _seed(env)

    await _rewind(env, s.sid, s.u2)
    await env.wait_for()

    kinds = env.kinds()
    assert ("messages.truncated", {"session_id": s.sid, "desde_id": s.u2}) in env.events
    assert kinds.index("messages.truncated") < kinds.index("message.created")
    stored = env.query(
        env.db_gateway,
        "SELECT payload FROM eventos WHERE tipo = 'messages.truncated'",
    )
    assert len(stored) == 1


async def test_rewind_keeps_agent_state(env: Env) -> None:
    s = await _seed(env)
    await env.history.save_state(
        "dev",
        ConversationState(sticky_skills={"x": 1}, sticky_tools={}),
        channel="gateway",
        chat_id=s.sid,
    )

    await _rewind(env, s.sid, s.u2)
    await env.wait_for()

    state = await env.history.load_state("dev", channel="gateway", chat_id=s.sid)
    assert state.sticky_skills == {"x": 1}


async def test_unread_count_after_rewind_excludes_erased_messages(env: Env) -> None:
    s = await _seed(env)

    await _rewind(env, s.sid, s.u2)
    await env.wait_for()

    items = (await env.http.get("/v1/sessions", headers=env.headers)).json()["sesiones"]
    unread = {i["session_id"]: i["no_leidos"] for i in items}[s.sid]
    assert unread == len(_events(env, s.sid))
    assert "two" not in _events(env, s.sid)
    assert unread < 5 + 2  # the 5 seeded events were not all kept


# --- refusals: nothing is erased ----------------------------------------------------


async def _assert_untouched(e: Env, s: Seeded) -> None:
    assert _ids(e, s.sid) == [s.u1, s.a1, s.u2, s.a2]
    assert len(_file_ids(e, s.sid)) == 2
    assert s.file_u2.exists()
    assert len(_events(e, s.sid)) == 5
    assert "messages.truncated" not in e.kinds()


async def test_id_of_another_session_is_422_and_erases_nothing(env: Env) -> None:
    s = await _seed(env)
    other = await _seed(env)

    r = await _rewind(env, s.sid, other.u2)

    assert r.status_code == 422
    assert r.json()["error"] == "rebobinado_invalido"
    await _assert_untouched(env, s)
    assert len(_ids(env, other.sid)) == 4


async def test_id_of_an_assistant_row_is_422_and_erases_nothing(env: Env) -> None:
    s = await _seed(env)

    r = await _rewind(env, s.sid, s.a1)

    assert r.status_code == 422
    assert r.json()["error"] == "rebobinado_invalido"
    await _assert_untouched(env, s)


async def test_unknown_id_is_422_and_erases_nothing(env: Env) -> None:
    s = await _seed(env)

    r = await _rewind(env, s.sid, 99999)

    assert r.status_code == 422
    assert r.json()["error"] == "rebobinado_invalido"
    await _assert_untouched(env, s)


async def test_non_integer_id_is_422_and_erases_nothing(env: Env) -> None:
    s = await _seed(env)

    r = await _rewind(env, s.sid, "dos")

    assert r.status_code == 422
    await _assert_untouched(env, s)


async def test_running_turn_is_409_and_erases_nothing(env: Env) -> None:
    s = await _seed(env)
    env.run_agent.wait = asyncio.Event()
    first = await env.send(s.sid, "se queda corriendo")
    assert first.status_code == 202
    await env.run_agent.has_started.wait()
    while len(_ids(env, s.sid)) < 5:  # the fake turn writes its user row right after starting
        await asyncio.sleep(0.01)
    before = _ids(env, s.sid)

    r = await _rewind(env, s.sid, s.u2)

    assert r.status_code == 409
    assert r.json()["error"] == "turno_en_curso"
    assert _ids(env, s.sid) == before
    assert s.u2 in before and s.file_u2.exists()
    assert "messages.truncated" not in env.kinds()
    env.run_agent.wait.set()
    await env.wait_for()


async def test_invalid_upload_with_rewind_erases_nothing(env: Env) -> None:
    s = await _seed(env)

    r = await env.http.post(
        f"/v1/sessions/{s.sid}/messages",
        files=[
            ("texto", (None, "x")),
            ("rebobinar_desde", (None, str(s.u2))),
            ("campo_raro", ("a.txt", b"a", "text/plain")),
        ],
        headers=env.headers,
    )

    assert r.status_code == 422
    await _assert_untouched(env, s)


# --- a normal send still behaves as before ------------------------------------------


async def test_json_send_without_rewind_erases_nothing(env: Env) -> None:
    s = await _seed(env)

    r = await env.send(s.sid, "otro")
    await env.wait_for()

    assert r.status_code == 202
    assert _ids(env, s.sid)[:4] == [s.u1, s.a1, s.u2, s.a2]
    assert len(_ids(env, s.sid)) == 6
    assert "messages.truncated" not in env.kinds()


async def test_multipart_send_without_rewind_erases_nothing(env: Env) -> None:
    s = await _seed(env)

    r = await env.http.post(
        f"/v1/sessions/{s.sid}/messages",
        files=[("texto", (None, "otro"))],
        headers=env.headers,
    )
    await env.wait_for()

    assert r.status_code == 202
    assert len(_ids(env, s.sid)) == 6
    assert "messages.truncated" not in env.kinds()


async def test_unknown_json_key_is_still_422(env: Env) -> None:
    s = await _seed(env)

    r = await env.http.post(
        f"/v1/sessions/{s.sid}/messages",
        json={"texto": "x", "otra": 1},
        headers=env.headers,
    )

    assert r.status_code == 422
    assert r.json()["error"] == "solicitud_invalida"
    assert len(_ids(env, s.sid)) == 4


async def test_huge_id_is_422_and_erases_nothing(env: Env) -> None:
    s = await _seed(env)

    r = await _rewind(env, s.sid, 10**30)

    assert r.status_code == 422
    assert r.json()["error"] == "solicitud_invalida"
    await _assert_untouched(env, s)
