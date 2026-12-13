"""Nada de lo que sale hacia la app lleva la ruta del servidor: sale como ``file:<file_id>``.

``history.db`` conserva la ruta real (el agente la necesita). La asociación fichero→mensaje
se guarda al escribir el mensaje, así que dos subidas de los mismos bytes son dos adjuntos.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from inaki.shared.message import Message, Role
from tests.channels.gateway.test_media import JPEG, Env, env  # noqa: F401
from tests.channels.gateway.test_turns import FakeRunAgent

PDF = b"%PDF-1.4 mismos bytes"


class RunAgentLikeTheKernel(FakeRunAgent):
    """Como el kernel: el mensaje del usuario entra a ``history.db`` al empezar el turno."""

    async def execute(self, **kw: Any) -> str:
        assert self.history is not None
        if kw["user_input"]:  # el turno derivado de un álbum no trae entrada propia
            await self.history.append(
                "dev",
                Message(role=Role.USER, content=kw["user_input"]),
                channel=kw["channel"],
                chat_id=kw["chat_id"],
            )
        return await super().execute(**kw)


@pytest.fixture
def e(env: Env) -> Env:  # noqa: F811
    new_value = RunAgentLikeTheKernel(history=env.history)
    env.agent.run_agent = new_value
    env.run_agent = new_value
    return env


async def _page(e: Env, sid: str) -> list[dict[str, Any]]:
    h = await e.http.get(f"/v1/sessions/{sid}/messages", headers=e.headers)
    assert h.status_code == 200
    return list(h.json()["mensajes"])


async def test_message_with_file_reaches_app_with_file_id_and_not_path(
    e: Env,
) -> None:
    sid = await e.create_session()

    r = await e.post(
        sid, data={"texto": "leelo"}, files=[("files", ("informe.pdf", PDF, "application/pdf"))]
    )
    await e.wait_for()

    fid = r.json()["adjuntos"][0]["file_id"]
    path = (await e.file(fid)).path
    # message.created
    created = [p["message"] for p in e.payloads("message.created")]
    user = [m for m in created if m["role"] == "user"][0]
    assert user["content"] == f"@file informe.pdf (application/pdf) at file:{fid}\n@caption: leelo"
    # la página de historial
    page = [m for m in await _page(e, sid) if m["role"] == "user"]
    assert page[0]["content"] == user["content"]
    assert [a["file_id"] for a in page[0]["adjuntos"]] == [fid]
    # el replay del evento durable
    saved = await e.app.state.sessions.events_since("marta", 0)
    replay = [e.payload["message"] for e in saved if e.kind == "message.created"]
    assert all(path not in str(m) for m in replay)
    assert any(f"file:{fid}" in m["content"] for m in replay)
    assert all(path not in str(p) for p in e.payloads("message.created"))


async def test_history_db_keeps_real_file_path(e: Env) -> None:
    sid = await e.create_session()

    r = await e.post(
        sid, data={"texto": "leelo"}, files=[("files", ("informe.pdf", PDF, "application/pdf"))]
    )
    await e.wait_for()

    path = (await e.file(r.json()["adjuntos"][0]["file_id"])).path
    user = [c for role, c in await e.rows(sid) if role is Role.USER]
    assert user == [f"@file informe.pdf (application/pdf) at {path}\n@caption: leelo"]


async def test_two_uploads_of_same_bytes_are_two_attachments_each_with_own_id(
    e: Env,
) -> None:
    sid = await e.create_session()

    r1 = await e.post(
        sid, data={"texto": "uno"}, files=[("files", ("a.pdf", PDF, "application/pdf"))]
    )
    await e.wait_for()
    r2 = await e.post(
        sid, data={"texto": "dos"}, files=[("files", ("b.pdf", PDF, "application/pdf"))]
    )
    await e.wait_for()

    id1 = r1.json()["adjuntos"][0]["file_id"]
    id2 = r2.json()["adjuntos"][0]["file_id"]
    assert id1 != id2
    assert (await e.file(id1)).path == (await e.file(id2)).path
    users = [m for m in await _page(e, sid) if m["role"] == "user"]
    by_id = {m["adjuntos"][0]["nombre"]: m for m in users}
    assert [a["file_id"] for a in by_id["a.pdf"]["adjuntos"]] == [id1]
    assert [a["file_id"] for a in by_id["b.pdf"]["adjuntos"]] == [id2]
    assert f"at file:{id1}\n" in by_id["a.pdf"]["content"]
    assert f"at file:{id2}\n" in by_id["b.pdf"]["content"]
    announced = [p["message"] for p in e.payloads("message.created")]
    assert [m["content"] for m in announced if m["role"] == "user"] == [
        by_id["a.pdf"]["content"],
        by_id["b.pdf"]["content"],
    ]


async def test_album_with_same_bytes_lists_each_file_in_its_message(
    e: Env,
) -> None:
    sid = await e.create_session()

    r = await e.post(
        sid,
        files=[
            ("files", ("a.pdf", PDF, "application/pdf")),
            ("files", ("b.pdf", PDF, "application/pdf")),
        ],
    )
    await e.wait_for()

    ids = [a["file_id"] for a in r.json()["adjuntos"]]
    page = [m for m in await _page(e, sid) if m["role"] == "user"]
    assert len(page) == 1
    assert sorted(a["file_id"] for a in page[0]["adjuntos"]) == sorted(ids)
    assert (await e.file(ids[0])).path not in page[0]["content"]


async def test_photo_analysis_is_rewritten_as_file_id(
    e: Env,
) -> None:
    sid = await e.create_session()
    assert await e.registry.try_mark_busy(("dev", "gateway", sid))
    e.events.clear()

    r = await e.post(sid, files=[("files", ("gato.jpg", JPEG, "image/jpeg"))])
    await e.wait_for()

    fid = r.json()["adjuntos"][0]["file_id"]
    path = (await e.file(fid)).path
    # history.db: la ruta real, también en el delta del análisis
    assert f"@analysis (for {path}): Se ve un gato en una ventana." in [
        c for _, c in await e.rows(sid)
    ]
    messages = await _page(e, sid)
    assert f"@analysis (for file:{fid}): Se ve un gato en una ventana." in [
        m["content"] for m in messages
    ]
    assert all(path not in m["content"] for m in messages)


async def test_assistant_reply_and_intermediates_do_not_carry_path(
    e: Env,
) -> None:
    sid = await e.create_session()
    r = await e.post(
        sid, data={"texto": "uno"}, files=[("files", ("a.pdf", PDF, "application/pdf"))]
    )
    await e.wait_for()
    fid = r.json()["adjuntos"][0]["file_id"]
    path = (await e.file(fid)).path
    e.run_agent.response = f"lo dejé en {path}"

    async def steps(sink: Any) -> None:
        await sink.emit(f"leyendo {path}")

    e.run_agent.steps = steps  # type: ignore[attr-defined]
    e.events.clear()
    await e.post(sid, data={"texto": "otra"})
    await e.wait_for()

    assert e.payloads("turn.intermediate") == [{"session_id": sid, "text": f"leyendo file:{fid}"}]
    assistant = [
        p["message"]["content"]
        for p in e.payloads("message.created")
        if p["message"]["role"] == "assistant"
    ]
    assert assistant == [f"lo dejé en file:{fid}"]


async def test_without_attachments_history_comes_out_as_before(e: Env) -> None:
    sid = await e.create_session()

    await e.post(sid, data={"texto": "hola /tmp/x.pdf"})
    await e.wait_for()

    messages = await _page(e, sid)
    assert [m["content"] for m in messages if m["role"] == "user"] == ["hola /tmp/x.pdf"]
    assert all("adjuntos" not in m for m in messages)


async def test_older_gateway_db_gains_message_id_column_without_losing_rows(
    tmp_path: Path,
) -> None:
    import sqlite3

    from inaki.channels.gateway.files import SqliteFiles

    db = tmp_path / "gateway.db"
    with_ = sqlite3.connect(db)
    with_.execute(
        "CREATE TABLE ficheros (file_id TEXT PRIMARY KEY, usuario_id TEXT NOT NULL, "
        "session_id TEXT, agent_id TEXT NOT NULL, ruta TEXT NOT NULL, nombre TEXT NOT NULL, "
        "mime TEXT NOT NULL, sha256 TEXT NOT NULL, tamano INTEGER NOT NULL, creado TEXT NOT NULL)"
    )
    with_.execute(
        "INSERT INTO ficheros VALUES ('f1', 'marta', 's1', 'dev', '/ws/a.pdf', 'a.pdf', "
        "'application/pdf', 'x', 3, '2026-01-01T00:00:00+00:00')"
    )
    with_.commit()
    with_.close()

    files = SqliteFiles(db)
    await files.ensure_schema()
    await SqliteFiles(db).ensure_schema()  # idempotente

    row = await files.get("f1")
    assert row is not None and row.message_id is None and row.path == "/ws/a.pdf"


async def test_files_without_known_association_fall_back_by_path_one_per_message(
    e: Env,
) -> None:
    sid = await e.create_session()
    r1 = await e.post(
        sid, data={"texto": "uno"}, files=[("files", ("a.pdf", PDF, "application/pdf"))]
    )
    await e.wait_for()
    r2 = await e.post(
        sid, data={"texto": "dos"}, files=[("files", ("b.pdf", PDF, "application/pdf"))]
    )
    await e.wait_for()
    id1, id2 = (r["adjuntos"][0]["file_id"] for r in (r1.json(), r2.json()))
    # una fila vieja: ninguna asociación guardada
    import aiosqlite

    async with aiosqlite.connect(e.app.state.files._db_path) as db:  # noqa: SLF001
        await db.execute("UPDATE ficheros SET mensaje_id = NULL")
        await db.commit()

    users = [m for m in await _page(e, sid) if m["role"] == "user"]

    # el fichero más viejo va al mensaje más viejo, y cada mensaje recibe solo uno
    assert [
        [a["file_id"] for a in m["adjuntos"]] for m in sorted(users, key=lambda m: m["id"])
    ] == [
        [id1],
        [id2],
    ]


def test_rewrite_does_not_cut_longer_path_starting_the_same() -> None:
    from inaki.channels.gateway.messages import rewrite_paths

    refs = {"/w/a.png": "file:1"}

    assert rewrite_paths("ver /w/a.png.bak y /w/a.png2", refs) == "ver /w/a.png.bak y /w/a.png2"
    assert rewrite_paths("ver /w/a.png/x", refs) == "ver /w/a.png/x"
    # Al final de una frase o entre signos sí es la ruta del fichero.
    assert rewrite_paths("ver /w/a.png. Y (/w/a.png)", refs) == "ver file:1. Y (file:1)"


async def test_uploaded_image_dimensions_reach_the_post_response_and_the_history_page(
    e: Env,
) -> None:
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (30, 50)).save(buffer, "PNG")
    sid = await e.create_session()

    r = await e.post(
        sid, data={"texto": "mira"}, files=[("files", ("foto.png", buffer.getvalue(), "image/png"))]
    )
    await e.wait_for()

    (attachment,) = r.json()["adjuntos"]
    assert (attachment["ancho"], attachment["alto"]) == (30, 50)
    user = [m for m in await _page(e, sid) if m["role"] == "user"][0]
    assert [(a["ancho"], a["alto"]) for a in user["adjuntos"]] == [(30, 50)]
