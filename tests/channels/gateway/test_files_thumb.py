"""``GET /v1/files/{file_id}/thumb``: JPEG thumbnails (320 px, EXIF applied) cached on disk."""

from __future__ import annotations

import io
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from PIL import Image

from inaki.channels.gateway.files import File
from tests.channels.gateway.factory import Env, build
from tests.conftest import FakeIdentityGate


@pytest.fixture
async def env(tmp_path: Path, fake_identity_gate: FakeIdentityGate) -> AsyncIterator[Env]:
    async with build(tmp_path, fake_identity_gate) as e:
        yield e


def _encode(image: Image.Image, fmt: str, **kwargs: object) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, fmt, **kwargs)
    return buffer.getvalue()


def _split(width: int, height: int, orientation: int | None = None) -> bytes:
    """Left half red, right half blue (a JPEG, optionally with an EXIF orientation)."""
    image = Image.new("RGB", (width, height), (0, 0, 255))
    image.paste((255, 0, 0), (0, 0, width // 2, height))
    exif = Image.Exif()
    if orientation is not None:
        exif[0x0112] = orientation
    return _encode(image, "JPEG", exif=exif, quality=95)


async def _store(
    env: Env,
    data: bytes,
    name: str = "f.jpg",
    mime: str = "image/jpeg",
    user: str = "marta",
    session: str = "s1",
) -> File:
    return await env.app.state.file_store.save(
        workspace=str(env.workspace),
        user_id=user,
        session_id=session,
        agent_id="dev",
        name=name,
        mime=mime,
        data=data,
    )


def _decode(content: bytes) -> Image.Image:
    image = Image.open(io.BytesIO(content))
    image.load()
    return image


def _pixel(image: Image.Image, xy: tuple[int, int]) -> tuple[int, ...]:
    value = image.convert("RGB").getpixel(xy)
    assert isinstance(value, tuple)
    return value


def _thumbs(env: Env) -> list[Path]:
    directory = env.db_gateway.parent / "gateway_thumbs"
    return sorted(directory.glob("*")) if directory.exists() else []


async def test_requires_bearer(env: Env) -> None:
    assert (await env.http.get("/v1/files/x/thumb")).status_code == 401


async def test_large_image_is_scaled_to_320_on_the_longest_side_as_jpeg(env: Env) -> None:
    file = await _store(env, _split(800, 400))

    r = await env.http.get(f"/v1/files/{file.file_id}/thumb", headers=env.headers)

    assert r.status_code == 200
    assert r.headers["content-type"] == "image/jpeg"
    assert r.content[:3] == b"\xff\xd8\xff"
    thumb = _decode(r.content)
    assert thumb.format == "JPEG"
    assert thumb.size == (320, 160)


async def test_portrait_image_longest_side_is_the_height(env: Env) -> None:
    file = await _store(env, _split(300, 900))

    r = await env.http.get(f"/v1/files/{file.file_id}/thumb", headers=env.headers)

    assert _decode(r.content).size == (107, 320)


async def test_png_is_converted_to_jpeg(env: Env) -> None:
    data = _encode(Image.new("RGB", (640, 640), (10, 200, 30)), "PNG")
    file = await _store(env, data, "a.png", "image/png")

    r = await env.http.get(f"/v1/files/{file.file_id}/thumb", headers=env.headers)

    thumb = _decode(r.content)
    assert (thumb.format, thumb.size) == ("JPEG", (320, 320))


async def test_small_image_is_not_upscaled(env: Env) -> None:
    file = await _store(env, _split(100, 50))

    r = await env.http.get(f"/v1/files/{file.file_id}/thumb", headers=env.headers)

    assert _decode(r.content).size == (100, 50)


async def test_exif_orientation_is_applied(env: Env) -> None:
    # Stored 600x300 with orientation 6 (rotate 90° clockwise to display): shown as 300x600,
    # the stored left half (red) ends up on TOP.
    file = await _store(env, _split(600, 300, orientation=6))

    r = await env.http.get(f"/v1/files/{file.file_id}/thumb", headers=env.headers)

    thumb = _decode(r.content).convert("RGB")
    assert thumb.size == (160, 320)
    red = _pixel(thumb, (80, 20))
    blue = _pixel(thumb, (80, 300))
    assert red[0] > 200 and red[2] < 80
    assert blue[2] > 200 and blue[0] < 80


async def test_transparency_is_flattened_on_white(env: Env) -> None:
    data = _encode(Image.new("RGBA", (400, 400), (255, 0, 0, 0)), "PNG")
    file = await _store(env, data, "t.png", "image/png")

    r = await env.http.get(f"/v1/files/{file.file_id}/thumb", headers=env.headers)

    pixel = _pixel(_decode(r.content), (10, 10))
    assert min(pixel) > 240


async def test_long_lived_immutable_cache_headers(env: Env) -> None:
    file = await _store(env, _split(800, 400))

    r = await env.http.get(f"/v1/files/{file.file_id}/thumb", headers=env.headers)

    cache = r.headers["cache-control"]
    assert "max-age=31536000" in cache and "immutable" in cache and "private" in cache
    assert r.headers["x-content-type-options"] == "nosniff"


async def test_generated_once_and_cached_on_disk_under_the_data_dir(env: Env) -> None:
    file = await _store(env, _split(800, 400))
    assert _thumbs(env) == []

    first = await env.http.get(f"/v1/files/{file.file_id}/thumb", headers=env.headers)
    (cached,) = _thumbs(env)
    stamp = cached.stat().st_mtime_ns
    second = await env.http.get(f"/v1/files/{file.file_id}/thumb", headers=env.headers)

    assert cached.name == f"{file.sha256}.jpg"
    assert cached.parent == env.db_gateway.parent / "gateway_thumbs"
    assert cached.read_bytes() == first.content == second.content
    assert cached.stat().st_mtime_ns == stamp  # not regenerated
    # nothing is written next to the stored files
    assert sorted(p.name for p in (env.workspace / "gateway").iterdir()) == [f"{file.sha256}.jpg"]


async def test_missing_foreign_and_vanished_files_are_the_same_404_as_the_download(
    env: Env,
) -> None:
    file = await _store(env, _split(800, 400))
    gone = await _store(env, _split(640, 480), "gone.jpg")
    Path(gone.path).unlink()

    cases = [
        (f"/v1/files/{file.file_id}", env.headers_luis),  # foreign
        ("/v1/files/no-existe", env.headers),  # missing
        (f"/v1/files/{gone.file_id}", env.headers),  # row without file on disk
    ]
    for url, headers in cases:
        download = await env.http.get(url, headers=headers)
        thumb = await env.http.get(f"{url}/thumb", headers=headers)
        assert (thumb.status_code, thumb.json()) == (404, download.json())
        assert thumb.json()["error"] == "fichero_no_encontrado"
    assert _thumbs(env) == []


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
async def test_non_images_and_undecodable_images_are_404_miniatura_no_disponible(
    env: Env, name: str, mime: str, data: bytes
) -> None:
    file = await _store(env, data, name, mime)

    r = await env.http.get(f"/v1/files/{file.file_id}/thumb", headers=env.headers)

    assert r.status_code == 404
    assert r.json()["error"] == "miniatura_no_disponible"
    assert _thumbs(env) == []


async def test_enormous_image_is_refused_instead_of_decoded(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from inaki.channels.gateway import thumbnails

    monkeypatch.setattr(thumbnails, "MAX_SOURCE_PIXELS", 1000)
    file = await _store(env, _split(100, 100))

    r = await env.http.get(f"/v1/files/{file.file_id}/thumb", headers=env.headers)

    assert r.status_code == 404 and r.json()["error"] == "miniatura_no_disponible"


async def test_download_still_serves_the_original_bytes(env: Env) -> None:
    data = _split(800, 400)
    file = await _store(env, data)
    await env.http.get(f"/v1/files/{file.file_id}/thumb", headers=env.headers)

    r = await env.http.get(f"/v1/files/{file.file_id}", headers=env.headers)

    assert r.status_code == 200 and r.content == data


# --- cleanup --------------------------------------------------------------------------


async def test_deleting_the_session_removes_the_thumbnail_of_an_orphan_file(env: Env) -> None:
    sid = await env.create_session()
    file = await _store(env, _split(800, 400), session=sid)
    await env.http.get(f"/v1/files/{file.file_id}/thumb", headers=env.headers)
    assert len(_thumbs(env)) == 1

    r = await env.delete(sid, consolidate="no")

    assert r.status_code == 200, r.text
    assert not Path(file.path).exists()
    assert _thumbs(env) == []


async def test_thumbnail_stays_while_another_row_still_references_the_content(env: Env) -> None:
    data = _split(800, 400)
    sid = await env.create_session()
    other = await env.create_session()
    mine = await _store(env, data, session=sid)
    await _store(env, data, session=other)  # same bytes, same path, other session
    await env.http.get(f"/v1/files/{mine.file_id}/thumb", headers=env.headers)

    await env.delete(sid, consolidate="no")

    assert Path(mine.path).exists()
    assert len(_thumbs(env)) == 1
    await env.delete(other, consolidate="no")
    assert _thumbs(env) == []


async def test_discarding_saved_files_removes_their_thumbnail(env: Env) -> None:
    file = await _store(env, _split(800, 400))
    await env.http.get(f"/v1/files/{file.file_id}/thumb", headers=env.headers)

    await env.app.state.file_store.discard(str(env.workspace), [file])

    assert not Path(file.path).exists()
    assert _thumbs(env) == []
