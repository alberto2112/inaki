"""Media metadata on gateway attachments: ``ancho`` / ``alto`` (pixels, after EXIF orientation).

Computed when the ``ficheros`` row is created (user uploads and agent deliveries), stored in
nullable columns of ``gateway.db`` and emitted by ``File.a_json()`` only when known.
``duracion_ms`` is deliberately absent: no audio/video decoder is a declared dependency.
"""

from __future__ import annotations

import asyncio
import io
import sqlite3
from pathlib import Path

import pytest
from PIL import Image

from inaki.channels.gateway.files import FileStore, SqliteFiles

BASE_KEYS = {"file_id", "nombre", "mime", "tamano"}


def _png(width: int, height: int) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), (10, 20, 30)).save(buffer, "PNG")
    return buffer.getvalue()


def _jpeg(width: int, height: int, orientation: int | None = None) -> bytes:
    image = Image.new("RGB", (width, height), (200, 100, 50))
    exif = Image.Exif()
    if orientation is not None:
        exif[0x0112] = orientation
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", exif=exif)
    return buffer.getvalue()


@pytest.fixture
def store(tmp_path: Path) -> FileStore:
    return FileStore(SqliteFiles(tmp_path / "gateway.db"))


async def _save(store: FileStore, tmp_path: Path, name: str, mime: str | None, data: bytes):
    return await store.save(
        workspace=str(tmp_path / "ws"),
        user_id="marta",
        session_id="s1",
        agent_id="dev",
        name=name,
        mime=mime,
        data=data,
    )


async def test_uploaded_png_gets_dimensions_persisted_and_in_a_json(
    store: FileStore, tmp_path: Path
) -> None:
    file = await _save(store, tmp_path, "gato.png", "image/png", _png(40, 20))

    assert (file.width, file.height) == (40, 20)
    reloaded = await SqliteFiles(tmp_path / "gateway.db").get(file.file_id)
    assert reloaded is not None
    assert (reloaded.width, reloaded.height) == (40, 20)
    assert reloaded.a_json() == {
        "file_id": file.file_id,
        "nombre": "gato.png",
        "mime": "image/png",
        "tamano": len(_png(40, 20)),
        "ancho": 40,
        "alto": 20,
    }


@pytest.mark.parametrize(
    ("orientation", "expected"),
    [(None, (40, 20)), (1, (40, 20)), (3, (40, 20)), (6, (20, 40)), (8, (20, 40)), (5, (20, 40))],
)
async def test_dimensions_are_taken_after_exif_orientation(
    store: FileStore, tmp_path: Path, orientation: int | None, expected: tuple[int, int]
) -> None:
    file = await _save(store, tmp_path, "f.jpg", "image/jpeg", _jpeg(40, 20, orientation))

    assert (file.width, file.height) == expected
    assert (file.a_json()["ancho"], file.a_json()["alto"]) == expected


async def test_agent_delivery_copy_gets_dimensions(store: FileStore, tmp_path: Path) -> None:
    source = tmp_path / "origen" / "grafico.png"
    source.parent.mkdir()
    source.write_bytes(_png(64, 32))

    file = await store.copy(
        workspace=str(tmp_path / "ws"),
        user_id="marta",
        session_id="s1",
        agent_id="dev",
        source=source,
    )

    assert (file.width, file.height) == (64, 32)
    assert file.a_json()["ancho"] == 64 and file.a_json()["alto"] == 32


@pytest.mark.parametrize(
    ("name", "mime", "data"),
    [
        ("informe.pdf", "application/pdf", b"%PDF-1.4"),
        ("nota.ogg", "audio/ogg", b"OggS"),
        ("clip.mp4", "video/mp4", b"ftyp"),
        ("roto.png", "image/png", b"no soy una imagen"),
        ("vector.svg", "image/svg+xml", b"<svg xmlns='http://www.w3.org/2000/svg'/>"),
    ],
)
async def test_unknown_dimensions_leave_the_keys_out(
    store: FileStore, tmp_path: Path, name: str, mime: str, data: bytes
) -> None:
    file = await _save(store, tmp_path, name, mime, data)

    assert (file.width, file.height) == (None, None)
    assert set(file.a_json()) == BASE_KEYS
    reloaded = await SqliteFiles(tmp_path / "gateway.db").get(file.file_id)
    assert reloaded is not None and set(reloaded.a_json()) == BASE_KEYS


def test_a_json_never_emits_duracion_ms() -> None:
    from datetime import datetime, timezone

    from inaki.channels.gateway.files import File

    file = File(
        file_id="f",
        user_id="u",
        session_id="s",
        agent_id="a",
        path="/p",
        name="n.mp3",
        mime="audio/mpeg",
        sha256="h",
        size=1,
        created=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    assert "duracion_ms" not in file.a_json()


_OLD_SCHEMA = (
    "CREATE TABLE ficheros (file_id TEXT PRIMARY KEY, usuario_id TEXT NOT NULL, "
    "session_id TEXT, agent_id TEXT NOT NULL, ruta TEXT NOT NULL, nombre TEXT NOT NULL, "
    "mime TEXT NOT NULL, sha256 TEXT NOT NULL, tamano INTEGER NOT NULL, creado TEXT NOT NULL, "
    "mensaje_id INTEGER)"
)
_ROWS = (
    (
        "f1",
        "marta",
        "s1",
        "dev",
        "/ws/a.png",
        "a.png",
        "image/png",
        "h1",
        3,
        "2026-01-01T00:00:00+00:00",
        7,
    ),
    (
        "f2",
        "marta",
        "s1",
        "dev",
        "/ws/b.pdf",
        "b.pdf",
        "application/pdf",
        "h2",
        5,
        "2026-01-02T00:00:00+00:00",
        None,
    ),
)


def _old_db(path: Path, schema: str = _OLD_SCHEMA) -> None:
    db = sqlite3.connect(path)
    db.execute(schema)
    db.execute("CREATE INDEX ix_ficheros_sesion ON ficheros(usuario_id, session_id)")
    for row in _ROWS:
        columns = "?, " * 10 + "?" if "mensaje_id" in schema else "?, " * 9 + "?"
        db.execute(
            f"INSERT INTO ficheros VALUES ({columns})", row if "mensaje_id" in schema else row[:10]
        )
    db.commit()
    db.close()


async def test_old_schema_gains_the_columns_and_keeps_every_row(tmp_path: Path) -> None:
    db_path = tmp_path / "gateway.db"
    _old_db(db_path)

    files = SqliteFiles(db_path)
    await files.ensure_schema()
    await SqliteFiles(db_path).ensure_schema()  # idempotent

    columns = {r[1] for r in sqlite3.connect(db_path).execute("PRAGMA table_info(ficheros)")}
    assert {"ancho", "alto"} <= columns
    assert "duracion_ms" not in columns
    first = await files.get("f1")
    second = await files.get("f2")
    assert first is not None and second is not None
    assert (first.path, first.name, first.mime, first.size, first.message_id) == (
        "/ws/a.png",
        "a.png",
        "image/png",
        3,
        7,
    )
    assert (second.path, second.message_id) == ("/ws/b.pdf", None)
    assert (first.width, first.height, second.width, second.height) == (None, None, None, None)
    assert set(first.a_json()) == BASE_KEYS
    assert [f.file_id for f in await files.list_by_session("marta", "s1")] == ["f1", "f2"]


async def test_very_old_schema_without_message_id_also_migrates(tmp_path: Path) -> None:
    db_path = tmp_path / "gateway.db"
    _old_db(db_path, _OLD_SCHEMA.replace(", mensaje_id INTEGER", ""))

    files = SqliteFiles(db_path)
    await files.ensure_schema()

    row = await files.get("f1")
    assert row is not None and row.message_id is None and row.width is None


async def test_rows_created_after_migration_carry_dimensions(tmp_path: Path) -> None:
    db_path = tmp_path / "gateway.db"
    _old_db(db_path)
    store = FileStore(SqliteFiles(db_path))

    file = await _save(store, tmp_path, "nuevo.png", "image/png", _png(8, 6))

    reloaded = await SqliteFiles(db_path).get(file.file_id)
    assert reloaded is not None and (reloaded.width, reloaded.height) == (8, 6)
    old = await SqliteFiles(db_path).get("f1")
    assert old is not None and old.width is None


async def test_concurrent_ensure_schema_on_an_old_db_does_not_race(tmp_path: Path) -> None:
    db_path = tmp_path / "gateway.db"
    _old_db(db_path)

    await asyncio.gather(*[SqliteFiles(db_path).ensure_schema() for _ in range(3)])

    columns = {r[1] for r in sqlite3.connect(db_path).execute("PRAGMA table_info(ficheros)")}
    assert {"ancho", "alto"} <= columns
    files = SqliteFiles(db_path)
    assert [f.file_id for f in await files.list_by_session("marta", "s1")] == ["f1", "f2"]
