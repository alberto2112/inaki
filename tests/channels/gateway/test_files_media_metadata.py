"""Media metadata on gateway attachments: ``ancho`` / ``alto`` (pixels, after EXIF orientation).

Computed when the ``ficheros`` row is created (user uploads and agent deliveries), stored in
nullable columns of ``gateway.db`` and emitted by ``File.a_json()`` only when known.
``duracion_ms`` is deliberately absent: no audio/video decoder is a declared dependency.
"""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from PIL import Image

from inaki.channels.gateway.files import FileStore, SqliteFiles

# Every registered row knows its origin, so ``origen`` is part of the base attachment JSON.
BASE_KEYS = {"file_id", "nombre", "mime", "tamano", "origen"}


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
        "origen": "usuario",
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
