"""Who sent each file: the nullable ``origen`` column of ``ficheros`` (``usuario`` | ``agente``).

Set when the row is registered (uploads and voice notes → ``usuario``, ``send_file`` →
``agente``), added to an old ``gateway.db`` without losing rows, and backfilled once from the
role of the ``mensaje_id`` row in the agent's ``history.db`` where it can be resolved.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from inaki.channels.gateway.files import File, FileStore, SqliteFiles
from inaki.channels.gateway.origin_backfill import backfill_origin
from inaki.memory.adapters.sqlite_history_store import HistoryStoreSettings, SQLiteHistoryStore
from inaki.shared.message import Message, MessageOrigin, Role
from tests.channels.gateway.test_media import OGG, Env, env  # noqa: F401 — fixture reuse

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)

OLD_SCHEMA = """
    CREATE TABLE ficheros (
        file_id    TEXT PRIMARY KEY,
        usuario_id TEXT NOT NULL,
        session_id TEXT,
        agent_id   TEXT NOT NULL,
        ruta       TEXT NOT NULL,
        nombre     TEXT NOT NULL,
        mime       TEXT NOT NULL,
        sha256     TEXT NOT NULL,
        tamano     INTEGER NOT NULL,
        creado     TEXT NOT NULL,
        mensaje_id INTEGER,
        ancho      INTEGER,
        alto       INTEGER
    )
"""


def _old_row(db: sqlite3.Connection, file_id: str, session: str | None, message_id: int | None):
    db.execute(
        "INSERT INTO ficheros VALUES (?, 'marta', ?, 'dev', ?, ?, 'image/png', 'abc', 10, ?, ?, 4, 3)",
        (
            file_id,
            session,
            f"/ws/gateway/{file_id}.png",
            f"{file_id}.png",
            NOW.isoformat(),
            message_id,
        ),
    )


def _file(file_id: str, origin: str | None = None) -> File:
    return File(
        file_id=file_id,
        user_id="marta",
        session_id="s1",
        agent_id="dev",
        path=f"/ws/{file_id}",
        name="x.png",
        mime="image/png",
        sha256="abc",
        size=1,
        created=NOW,
        origin=origin,
    )


# --- registration ---------------------------------------------------------------------


async def test_upload_is_registered_as_usuario_and_exposed(tmp_path: Path) -> None:
    store = FileStore(SqliteFiles(tmp_path / "gateway.db"))

    file = await store.save(
        workspace=str(tmp_path / "ws"),
        user_id="marta",
        session_id="s1",
        agent_id="dev",
        name="a.txt",
        mime="text/plain",
        data=b"hola",
    )

    assert file.origin == "usuario"
    assert file.a_json()["origen"] == "usuario"
    reloaded = await store.files.get(file.file_id)
    assert reloaded is not None and reloaded.origin == "usuario"


async def test_agent_delivery_copy_is_registered_as_agente(tmp_path: Path) -> None:
    store = FileStore(SqliteFiles(tmp_path / "gateway.db"))
    source = tmp_path / "informe.txt"
    source.write_bytes(b"datos")

    file = await store.copy(
        workspace=str(tmp_path / "ws"),
        user_id="marta",
        session_id="s1",
        agent_id="dev",
        source=source,
    )

    assert file.origin == "agente"
    assert file.a_json()["origen"] == "agente"
    reloaded = await store.files.get(file.file_id)
    assert reloaded is not None and reloaded.origin == "agente"


async def test_voice_note_through_the_api_is_usuario(env: Env) -> None:  # noqa: F811
    sid = await env.create_session()

    r = await env.post(sid, files=[("voz", ("nota.ogg", OGG, "audio/ogg"))])
    await env.wait_for()

    (attachment,) = r.json()["adjuntos"]
    assert attachment["origen"] == "usuario"
    assert (await env.file(attachment["file_id"])).origin == "usuario"


async def test_file_upload_through_the_api_is_usuario(env: Env) -> None:  # noqa: F811
    sid = await env.create_session()

    r = await env.post(sid, files=[("files", ("a.txt", b"hola", "text/plain"))])
    await env.wait_for()

    (attachment,) = r.json()["adjuntos"]
    assert attachment["origen"] == "usuario"


def test_a_json_leaves_origen_out_when_unknown() -> None:
    assert "origen" not in _file("f1", None).a_json()
    assert _file("f1", "agente").a_json()["origen"] == "agente"
    assert set(_file("f1", None).a_json()) == {"file_id", "nombre", "mime", "tamano"}


# --- migration ------------------------------------------------------------------------


async def test_old_database_keeps_every_row_and_gains_the_column(tmp_path: Path) -> None:
    db_path = tmp_path / "gateway.db"
    with sqlite3.connect(db_path) as db:
        db.execute(OLD_SCHEMA)
        _old_row(db, "f1", "s1", 7)
        _old_row(db, "f2", None, None)

    files = SqliteFiles(db_path)
    await files.ensure_schema()

    with sqlite3.connect(db_path) as db:
        columns = [r[1] for r in db.execute("PRAGMA table_info(ficheros)")]
        rows = db.execute(
            "SELECT file_id, session_id, mensaje_id, ancho, alto, origen, voz FROM ficheros "
            "ORDER BY file_id"
        ).fetchall()
    assert columns[-2:] == ["origen", "voz"]
    assert rows == [("f1", "s1", 7, 4, 3, None, None), ("f2", None, None, 4, 3, None, None)]
    f1 = await files.get("f1")
    assert f1 is not None and f1.origin is None and "origen" not in f1.a_json()
    assert f1.voice is None


async def test_migration_is_idempotent_and_tolerates_a_concurrent_alter(tmp_path: Path) -> None:
    db_path = tmp_path / "gateway.db"
    with sqlite3.connect(db_path) as db:
        db.execute(OLD_SCHEMA)
        _old_row(db, "f1", "s1", 7)

    first, second = SqliteFiles(db_path), SqliteFiles(db_path)
    await first.ensure_schema()
    await second.ensure_schema()  # the column already exists: no "duplicate column name"
    await first.register(_file("f3", "agente"))

    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT COUNT(*) FROM ficheros").fetchone() == (2,)
        assert db.execute("SELECT origen FROM ficheros WHERE file_id='f3'").fetchone() == (
            "agente",
        )


async def test_fresh_database_has_the_column_once(tmp_path: Path) -> None:
    files = SqliteFiles(tmp_path / "gateway.db")
    await files.ensure_schema()
    with sqlite3.connect(tmp_path / "gateway.db") as db:
        names = [r[1] for r in db.execute("PRAGMA table_info(ficheros)")]
    assert names.count("origen") == 1


# --- backfill -------------------------------------------------------------------------


@pytest.fixture
async def backfill_env(tmp_path: Path):
    history = SQLiteHistoryStore(HistoryStoreSettings(db_filename=str(tmp_path / "history.db")))
    ids: dict[str, int] = {}

    async def add(name: str, message: Message) -> None:
        row = await history.append("dev", message, channel="gateway", chat_id="s1")
        assert row is not None
        ids[name] = row

    await add("user", Message(role=Role.USER, content="mira", timestamp=NOW))
    await add("assistant", Message(role=Role.ASSISTANT, content="toma", timestamp=NOW))
    await add(
        "scheduled",
        Message(role=Role.USER, content="tarea", timestamp=NOW, origin=MessageOrigin.SCHEDULER),
    )
    await add("tool", Message(role=Role.TOOL, content="out", timestamp=NOW, tool_call_id="c1"))
    # the same row id in ANOTHER session must not resolve a file of "s1"
    await history.append(
        "dev",
        Message(role=Role.USER, content="otra", timestamp=NOW),
        channel="gateway",
        chat_id="s2",
    )

    db_path = tmp_path / "gateway.db"
    with sqlite3.connect(db_path) as db:
        db.execute(OLD_SCHEMA)
        _old_row(db, "f-user", "s1", ids["user"])
        _old_row(db, "f-agent", "s1", ids["assistant"])
        _old_row(db, "f-scheduled", "s1", ids["scheduled"])
        _old_row(db, "f-tool", "s1", ids["tool"])
        _old_row(db, "f-missing", "s1", 9999)
        _old_row(db, "f-nomsg", "s1", None)
        _old_row(db, "f-nosession", None, ids["user"])
    files = SqliteFiles(db_path)
    await files.ensure_schema()
    agents = {"dev": SimpleNamespace(history_store=history)}
    return files, agents, db_path


def _origins(db_path: Path) -> dict[str, str | None]:
    with sqlite3.connect(db_path) as db:
        return dict(db.execute("SELECT file_id, origen FROM ficheros").fetchall())


async def test_backfill_resolves_roles_and_leaves_the_rest_null(backfill_env) -> None:
    files, agents, db_path = backfill_env

    updated = await backfill_origin(files, agents)

    assert _origins(db_path) == {
        "f-user": "usuario",
        "f-agent": "agente",
        "f-scheduled": None,  # a user row the person did not write: unknown, not "usuario"
        "f-tool": None,
        "f-missing": None,
        "f-nomsg": None,
        "f-nosession": None,
    }
    assert updated == 2


async def test_backfill_is_idempotent_and_never_overwrites(backfill_env) -> None:
    files, agents, db_path = backfill_env
    with sqlite3.connect(db_path) as db:
        db.execute("UPDATE ficheros SET origen = 'agente' WHERE file_id = 'f-user'")

    await backfill_origin(files, agents)
    before = _origins(db_path)
    again = await backfill_origin(files, agents)

    assert before["f-user"] == "agente"  # already known: untouched
    assert _origins(db_path) == before
    assert again == 0


async def test_backfill_skips_an_agent_that_is_gone_and_keeps_null(backfill_env) -> None:
    files, _, db_path = backfill_env

    assert await backfill_origin(files, {}) == 0
    assert set(_origins(db_path).values()) == {None}


async def test_backfill_survives_a_history_store_that_fails(backfill_env) -> None:
    files, _, db_path = backfill_env

    class Broken:
        async def message_roles(self, *a: object, **k: object) -> dict:
            raise sqlite3.OperationalError("boom")

    assert await backfill_origin(files, {"dev": SimpleNamespace(history_store=Broken())}) == 0
    assert set(_origins(db_path).values()) == {None}


async def test_backfill_survives_a_gateway_db_that_cannot_be_read(backfill_env, caplog) -> None:
    files, agents, db_path = backfill_env

    async def locked() -> list:
        raise sqlite3.OperationalError("database is locked")

    files.unresolved_origins = locked  # type: ignore[method-assign]

    with caplog.at_level("ERROR"):
        assert await backfill_origin(files, agents) == 0
    assert set(_origins(db_path).values()) == {None}
    assert "no se pudo rellenar el origen" in caplog.text


async def test_backfill_survives_a_gateway_db_that_cannot_be_written(backfill_env, caplog) -> None:
    files, agents, db_path = backfill_env

    async def locked(ids: list[str], origin: str) -> int:
        raise sqlite3.OperationalError("database is locked")

    files.set_origin = locked  # type: ignore[method-assign]

    with caplog.at_level("ERROR"):
        assert await backfill_origin(files, agents) == 0
    assert set(_origins(db_path).values()) == {None}
    assert "no se pudo rellenar el origen" in caplog.text


async def test_channel_start_migrates_and_backfills_an_old_database(tmp_path: Path) -> None:
    import socket

    from inaki.channels.gateway.channel import GatewayChannel
    from inaki.channels.gateway.config import GatewayListenerConfig
    from inaki.config.home import set_inaki_home
    from tests.channels.gateway.conftest import fake_agent
    from tests.conftest import FakeIdentityGate

    history = SQLiteHistoryStore(HistoryStoreSettings(db_filename=str(tmp_path / "history.db")))
    row = await history.append(
        "dev",
        Message(role=Role.ASSISTANT, content="toma", timestamp=NOW),
        channel="gateway",
        chat_id="s1",
    )
    db_path = tmp_path / "gateway.db"
    with sqlite3.connect(db_path) as db:
        db.execute(OLD_SCHEMA)
        _old_row(db, "f1", "s1", row)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])
    set_inaki_home(tmp_path)
    try:
        channel = GatewayChannel(
            GatewayListenerConfig(host="127.0.0.1", port=port, db_filename=str(db_path)),
            {"dev": fake_agent("dev", history)},  # type: ignore[dict-item]
            FakeIdentityGate(),
        )
        await channel.start()
        await channel.stop()
    finally:
        set_inaki_home(None)

    assert _origins(db_path) == {"f1": "agente"}
