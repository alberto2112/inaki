"""``GET /v1/files``: the caller's file library (filters, newest first, opaque cursor)."""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from inaki.channels.gateway.files import File
from tests.channels.gateway.factory import Env, build
from tests.conftest import FakeIdentityGate

T0 = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
async def env(tmp_path: Path, fake_identity_gate: FakeIdentityGate) -> AsyncIterator[Env]:
    async with build(tmp_path, fake_identity_gate) as e:
        yield e


async def _add(
    env: Env,
    file_id: str,
    *,
    user: str = "marta",
    session: str | None = "s1",
    name: str | None = None,
    mime: str = "image/png",
    minutes: int = 0,
    origin: str | None = None,
    message_id: int | None = None,
    size: int = 10,
    width: int | None = None,
    height: int | None = None,
    voice: bool | None = None,
) -> None:
    await env.app.state.files.register(
        File(
            file_id=file_id,
            user_id=user,
            session_id=session,
            agent_id="dev",
            path=f"/ws/{file_id}",
            name=name or f"{file_id}.bin",
            mime=mime,
            sha256="x",
            size=size,
            created=T0 + timedelta(minutes=minutes),
            message_id=message_id,
            width=width,
            height=height,
            origin=origin,
            voice=voice,
        )
    )


async def _ids(env: Env, query: str = "", headers: dict[str, str] | None = None) -> list[str]:
    r = await env.http.get(f"/v1/files{query}", headers=headers or env.headers)
    assert r.status_code == 200, r.text
    return [f["file_id"] for f in r.json()["ficheros"]]


async def test_requires_bearer(env: Env) -> None:
    assert (await env.http.get("/v1/files")).status_code == 401


async def test_empty_library(env: Env) -> None:
    r = await env.http.get("/v1/files", headers=env.headers)

    assert r.status_code == 200
    assert r.json() == {"ficheros": [], "siguiente": None}


async def test_item_shape_is_the_attachment_json_plus_session_message_and_created(
    env: Env,
) -> None:
    await _add(
        env,
        "f1",
        name="gato.png",
        origin="agente",
        message_id=7,
        size=123,
        width=40,
        height=20,
        minutes=5,
    )
    await _add(env, "f2", name="nota.ogg", mime="audio/ogg", minutes=1)

    r = await env.http.get("/v1/files", headers=env.headers)

    assert r.json()["ficheros"] == [
        {
            "file_id": "f1",
            "nombre": "gato.png",
            "mime": "image/png",
            "tamano": 123,
            "ancho": 40,
            "alto": 20,
            "origen": "agente",
            "session_id": "s1",
            "mensaje_id": 7,
            "creado": "2026-03-01T12:05:00+00:00",
            "voz": False,
        },
        {
            "file_id": "f2",
            "nombre": "nota.ogg",
            "mime": "audio/ogg",
            "tamano": 10,
            "session_id": "s1",
            "mensaje_id": None,
            "creado": "2026-03-01T12:01:00+00:00",
            "voz": False,
        },
    ]
    assert r.json()["siguiente"] is None


async def test_only_the_callers_rows_with_a_session(env: Env) -> None:
    await _add(env, "mine", minutes=1)
    await _add(env, "luis", user="luis", minutes=2)
    await _add(env, "no-session", session=None, minutes=3)

    assert await _ids(env) == ["mine"]
    assert await _ids(env, headers=env.headers_luis) == ["luis"]


async def test_newest_first_by_created_then_rowid(env: Env) -> None:
    await _add(env, "old", minutes=0)
    await _add(env, "tie-a", minutes=5)
    await _add(env, "tie-b", minutes=5)  # same instant, inserted later: comes first
    await _add(env, "new", minutes=9)

    assert await _ids(env) == ["new", "tie-b", "tie-a", "old"]


async def test_filter_by_session(env: Env) -> None:
    await _add(env, "a", session="s1", minutes=1)
    await _add(env, "b", session="s2", minutes=2)

    assert await _ids(env, "?session_id=s2") == ["b"]
    assert await _ids(env, "?session_id=nope") == []


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("image", ["img"]),
        ("video", ["vid"]),
        ("audio", ["aud"]),
        ("document", ["pdf", "bin", "txt"]),
    ],
)
async def test_filter_by_kind_derived_from_mime(env: Env, kind: str, expected: list[str]) -> None:
    await _add(env, "txt", mime="text/plain", minutes=1)
    await _add(env, "bin", mime="application/octet-stream", minutes=2)
    await _add(env, "pdf", mime="application/pdf", minutes=3)
    await _add(env, "img", mime="image/jpeg", minutes=4)
    await _add(env, "vid", mime="video/mp4", minutes=5)
    await _add(env, "aud", mime="audio/ogg", minutes=6)
    # document = "anything else", so the order is the newest-first one
    assert await _ids(env, f"?kind={kind}") == sorted(
        expected, key=["aud", "vid", "img", "pdf", "bin", "txt"].index
    )


async def test_filter_by_origin_maps_user_and_agent_to_the_stored_values(env: Env) -> None:
    await _add(env, "u", origin="usuario", minutes=1)
    await _add(env, "a", origin="agente", minutes=2)
    await _add(env, "unknown", origin=None, minutes=3)

    assert await _ids(env, "?origin=user") == ["u"]
    assert await _ids(env, "?origin=agent") == ["a"]
    assert await _ids(env) == ["unknown", "a", "u"]


async def test_search_is_a_case_insensitive_substring_of_the_name(env: Env) -> None:
    await _add(env, "1", name="Informe_Final.PDF", minutes=1)
    await _add(env, "2", name="foto ñandú.png", minutes=2)
    await _add(env, "3", name="otra cosa.txt", minutes=3)

    assert await _ids(env, "?q=informe") == ["1"]
    assert await _ids(env, "?q=FINAL.pdf") == ["1"]
    assert await _ids(env, "?q=ÑANDÚ") == ["2"]
    assert await _ids(env, "?q=cosa") == ["3"]  # substring anywhere
    assert await _ids(env, "?q=zzz") == []


async def test_search_treats_percent_and_underscore_literally(env: Env) -> None:
    await _add(env, "1", name="100%_real.txt", minutes=1)
    await _add(env, "2", name="1000real.txt", minutes=2)

    assert await _ids(env, "?q=100%25") == ["1"]
    assert await _ids(env, "?q=_real") == ["1"]


async def test_filters_combine(env: Env) -> None:
    await _add(env, "hit", session="s1", mime="image/png", origin="agente", name="gato.png")
    await _add(env, "wrong-origin", session="s1", origin="usuario", name="gato.png", minutes=1)
    await _add(env, "wrong-session", session="s2", origin="agente", name="gato.png", minutes=2)
    await _add(env, "wrong-kind", mime="audio/ogg", origin="agente", name="gato.ogg", minutes=3)

    query = "?session_id=s1&kind=image&origin=agent&q=gato"
    assert await _ids(env, query) == ["hit"]


async def test_cursor_pages_through_everything_without_gaps_or_repeats(env: Env) -> None:
    for i in range(7):
        await _add(env, f"f{i}", minutes=i // 2)  # pairs share an instant
    expected = [f"f{i}" for i in reversed(range(7))]

    seen: list[str] = []
    cursor: str | None = None
    pages = 0
    while True:
        query = "?limit=3" + (f"&before={cursor}" if cursor else "")
        body = (await env.http.get(f"/v1/files{query}", headers=env.headers)).json()
        seen += [f["file_id"] for f in body["ficheros"]]
        pages += 1
        cursor = body["siguiente"]
        if cursor is None:
            break
        assert isinstance(cursor, str) and cursor
    assert seen == expected
    assert pages == 3


async def test_exact_multiple_has_no_trailing_cursor(env: Env) -> None:
    for i in range(4):
        await _add(env, f"f{i}", minutes=i)

    body = (await env.http.get("/v1/files?limit=4", headers=env.headers)).json()

    assert len(body["ficheros"]) == 4
    assert body["siguiente"] is None


async def test_cursor_survives_a_new_file_arriving_between_pages(env: Env) -> None:
    for i in range(4):
        await _add(env, f"f{i}", minutes=i)
    first = (await env.http.get("/v1/files?limit=2", headers=env.headers)).json()
    await _add(env, "fresh", minutes=99)

    second = (
        await env.http.get(f"/v1/files?limit=2&before={first['siguiente']}", headers=env.headers)
    ).json()

    assert [f["file_id"] for f in second["ficheros"]] == ["f1", "f0"]


async def test_limit_defaults_to_50_and_is_capped_at_100(env: Env) -> None:
    with sqlite3.connect(env.db_gateway) as db:
        await _add(env, "seed")
        for i in range(120):
            db.execute(
                "INSERT INTO ficheros (file_id, usuario_id, session_id, agent_id, ruta, nombre, "
                "mime, sha256, tamano, creado) VALUES (?, 'marta', 's1', 'dev', '/x', 'n', "
                "'image/png', 'x', 1, ?)",
                (f"bulk{i}", (T0 + timedelta(minutes=i + 1)).isoformat()),
            )

    default = (await env.http.get("/v1/files", headers=env.headers)).json()
    huge = (await env.http.get("/v1/files?limit=1000", headers=env.headers)).json()

    assert len(default["ficheros"]) == 50 and default["siguiente"] is not None
    assert len(huge["ficheros"]) == 100 and huge["siguiente"] is not None


@pytest.mark.parametrize(
    "query",
    [
        "?kind=gif",
        "?kind=",
        "?origin=robot",
        "?origin=usuario",
        "?limit=0",
        "?limit=-3",
        "?limit=abc",
        "?before=no-es-un-cursor",
        "?before=",
        "?before=" + "A" * 5000,
        "?order=asc",
        "?order=",
        "?after_file=",
    ],
    ids=lambda q: q if len(q) < 40 else "huge-cursor",
)
async def test_invalid_values_are_422(env: Env, query: str) -> None:
    await _add(env, "f1")

    r = await env.http.get(f"/v1/files{query}", headers=env.headers)

    assert r.status_code == 422, r.text
    assert r.json()["error"] == "solicitud_invalida"


async def test_download_route_still_works_next_to_the_list(env: Env, tmp_path: Path) -> None:
    path = tmp_path / "hola.txt"
    path.write_bytes(b"hola")
    await env.app.state.files.register(
        File(
            file_id="dl1",
            user_id="marta",
            session_id="s1",
            agent_id="dev",
            path=str(path),
            name="hola.txt",
            mime="text/plain",
            sha256="x",
            size=4,
            created=T0,
        )
    )

    r = await env.http.get("/v1/files/dl1", headers=env.headers)

    assert r.status_code == 200 and r.content == b"hola"
    assert (await env.http.get("/v1/files/dl1", headers=env.headers_luis)).status_code == 404
    assert (await env.http.get("/v1/files/nope", headers=env.headers)).status_code == 404


async def test_index_on_user_and_created_exists_and_is_used(env: Env) -> None:
    await env.app.state.files.ensure_schema()
    with sqlite3.connect(env.db_gateway) as db:
        indexes = {r[1]: r for r in db.execute("PRAGMA index_list(ficheros)")}
        columns = [r[2] for r in db.execute("PRAGMA index_info(ix_ficheros_usuario_creado)")]
        plan = " ".join(
            str(r[3])
            for r in db.execute(
                "EXPLAIN QUERY PLAN SELECT file_id FROM ficheros WHERE usuario_id = 'm' "
                "AND session_id IS NOT NULL ORDER BY creado DESC, rowid DESC LIMIT 5"
            )
        )
    assert "ix_ficheros_usuario_creado" in indexes
    assert columns == ["usuario_id", "creado"]
    assert "ix_ficheros_usuario_creado" in plan


# --- order, start after a file, voice notes (audio cascade) ---------------------------


async def test_oldest_first_by_created_then_rowid(env: Env) -> None:
    await _add(env, "old", minutes=0)
    await _add(env, "tie-a", minutes=5)
    await _add(env, "tie-b", minutes=5)
    await _add(env, "new", minutes=9)

    assert await _ids(env, "?order=oldest") == ["old", "tie-a", "tie-b", "new"]
    assert await _ids(env, "?order=newest") == ["new", "tie-b", "tie-a", "old"]


async def test_cursor_pages_oldest_first_without_gaps_or_repeats(env: Env) -> None:
    for i in range(7):
        await _add(env, f"f{i}", minutes=i // 2)

    seen: list[str] = []
    cursor: str | None = None
    while True:
        query = "?order=oldest&limit=3" + (f"&before={cursor}" if cursor else "")
        body = (await env.http.get(f"/v1/files{query}", headers=env.headers)).json()
        seen += [f["file_id"] for f in body["ficheros"]]
        cursor = body["siguiente"]
        if cursor is None:
            break
    assert seen == [f"f{i}" for i in range(7)]


async def test_after_file_lists_a_sessions_later_audios_in_time_order(env: Env) -> None:
    await _add(env, "a1", mime="audio/mp4", minutes=1)
    await _add(env, "a2", mime="audio/mp4", minutes=2)
    await _add(env, "img", mime="image/png", minutes=3)
    await _add(env, "other-session", session="s2", mime="audio/mp4", minutes=4)
    await _add(env, "a3", mime="audio/ogg", minutes=5)
    await _add(env, "a4", mime="audio/ogg", minutes=6)

    query = "?session_id=s1&kind=audio&order=oldest&after_file=a2"
    assert await _ids(env, query) == ["a3", "a4"]
    first = (await env.http.get(f"/v1/files{query}&limit=1", headers=env.headers)).json()
    assert [f["file_id"] for f in first["ficheros"]] == ["a3"]
    # The next page goes on from the cursor, in the same order and filters.
    paged = f"?session_id=s1&kind=audio&order=oldest&before={first['siguiente']}"
    rest = (await env.http.get(f"/v1/files{paged}", headers=env.headers)).json()
    assert [f["file_id"] for f in rest["ficheros"]] == ["a4"]


async def test_after_file_newest_first_lists_the_older_ones(env: Env) -> None:
    for i in range(4):
        await _add(env, f"f{i}", minutes=i)

    assert await _ids(env, "?after_file=f2") == ["f1", "f0"]


async def test_after_the_last_file_is_empty(env: Env) -> None:
    await _add(env, "f0", minutes=0)
    await _add(env, "f1", minutes=1)

    body = (await env.http.get("/v1/files?order=oldest&after_file=f1", headers=env.headers)).json()
    assert body == {"ficheros": [], "siguiente": None}


async def test_after_a_file_that_is_not_the_callers_is_404(env: Env) -> None:
    await _add(env, "luis-file", user="luis")

    for file_id in ("luis-file", "missing"):
        r = await env.http.get(f"/v1/files?after_file={file_id}", headers=env.headers)
        assert r.status_code == 404, r.text
        assert r.json()["error"] == "fichero_no_encontrado"


async def test_after_file_together_with_a_cursor_is_422(env: Env) -> None:
    await _add(env, "f0", minutes=0)
    await _add(env, "f1", minutes=1)
    body = (await env.http.get("/v1/files?limit=1", headers=env.headers)).json()

    r = await env.http.get(
        f"/v1/files?after_file=f0&before={body['siguiente']}", headers=env.headers
    )

    assert r.status_code == 422, r.text
    assert r.json()["error"] == "solicitud_invalida"


async def test_each_item_says_whether_it_is_a_voice_note(env: Env) -> None:
    await _add(env, "note", name="voice.m4a", mime="audio/mp4", voice=True, minutes=1)
    await _add(env, "song", name="voice.m4a", mime="audio/mp4", voice=False, minutes=2)
    await _add(env, "legacy-note", name="voice.m4a", mime="audio/mp4", minutes=3)
    await _add(env, "legacy-song", name="tema.mp3", mime="audio/mpeg", minutes=4)
    await _add(env, "legacy-image", name="voice.m4a", mime="image/png", minutes=5)

    r = await env.http.get("/v1/files?order=oldest", headers=env.headers)

    flags = {f["file_id"]: f["voz"] for f in r.json()["ficheros"]}
    assert flags == {
        "note": True,
        "song": False,
        "legacy-note": True,
        "legacy-song": False,
        "legacy-image": False,
    }
