"""Tests de ``AgentAvatars`` (filesystem real en ``tmp_path``, imágenes generadas en memoria)."""

from __future__ import annotations

import hashlib
import io
import os
import re
from pathlib import Path

import pytest
from PIL import Image

from inaki.agents import avatar as avatar_module
from inaki.agents.avatar import AVATAR_FILENAME, AVATAR_SIDE, MAX_AVATAR_BYTES, AgentAvatars
from inaki.kernel.ports.agent_avatar_port import IAgentAvatars
from inaki.shared.errors import AgentNotFoundError, AvatarTooLargeError, InvalidAvatarImageError


def _png(
    size: tuple[int, int] = (64, 64), mode: str = "RGB", color: object = (200, 10, 10)
) -> bytes:
    buffer = io.BytesIO()
    Image.new(mode, size, color).save(buffer, "PNG")  # type: ignore[arg-type]
    return buffer.getvalue()


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    (tmp_path / "dev").mkdir()
    return tmp_path / "dev"


@pytest.fixture
def avatars(folder: Path) -> AgentAvatars:
    return AgentAvatars(lambda agent_id: folder if agent_id == "dev" else None)


def _stored(folder: Path) -> Image.Image:
    return Image.open(folder / AVATAR_FILENAME)


def test_implements_port(avatars: AgentAvatars) -> None:
    assert isinstance(avatars, IAgentAvatars)


def test_png_becomes_square_webp_with_stable_version(avatars: AgentAvatars, folder: Path) -> None:
    version = avatars.set("dev", _png())
    assert re.fullmatch(r"[0-9a-f]{12}", version)
    with _stored(folder) as image:
        assert image.format == "WEBP"
        assert image.size == (AVATAR_SIDE, AVATAR_SIDE) == (512, 512)
    raw = (folder / AVATAR_FILENAME).read_bytes()
    assert version == hashlib.sha256(raw).hexdigest()[:12]
    assert avatars.version("dev") == version == avatars.version("dev")
    served = avatars.get("dev")
    assert served is not None and served.data == raw and served.version == version


def test_non_square_is_center_cropped(avatars: AgentAvatars, folder: Path) -> None:
    image = Image.new("RGB", (200, 100), (255, 0, 0))
    for x in range(75, 125):  # franja central azul: lo que sobrevive al recorte
        for y in range(100):
            image.putpixel((x, y), (0, 0, 255))
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    avatars.set("dev", buffer.getvalue())
    with _stored(folder) as stored:
        assert stored.size == (512, 512)
        rgb = stored.convert("RGB")
        assert rgb.getpixel((256, 256))[2] > 200  # type: ignore[index]
        assert rgb.getpixel((5, 256))[0] > 200  # type: ignore[index]  # borde del recorte: rojo


def test_exif_rotation_is_applied(avatars: AgentAvatars, folder: Path) -> None:
    image = Image.new("RGB", (100, 50), (0, 255, 0))
    for x in range(50):  # mitad izquierda roja
        for y in range(50):
            image.putpixel((x, y), (255, 0, 0))
    exif = Image.Exif()
    exif[0x0112] = 6  # gira 90° a la derecha al mostrar
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=95, exif=exif)
    avatars.set("dev", buffer.getvalue())
    with _stored(folder) as stored:
        rgb = stored.convert("RGB")
        # Tras girar 90° horario, la mitad roja (izquierda) queda ARRIBA.
        assert rgb.getpixel((256, 20))[0] > 200  # type: ignore[index]
        assert rgb.getpixel((256, 490))[1] > 200  # type: ignore[index]


def test_rgba_keeps_alpha(avatars: AgentAvatars, folder: Path) -> None:
    avatars.set("dev", _png(mode="RGBA", color=(10, 20, 30, 0)))
    with _stored(folder) as stored:
        assert stored.mode == "RGBA"
        assert stored.getchannel("A").getpixel((256, 256)) == 0


def test_opaque_image_is_rgb(avatars: AgentAvatars, folder: Path) -> None:
    avatars.set("dev", _png())
    with _stored(folder) as stored:
        assert stored.mode == "RGB"


@pytest.mark.parametrize(
    "body",
    [
        b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"/>',
        os.urandom(2048),
        b"",
    ],
)
def test_undecodable_is_invalid(avatars: AgentAvatars, folder: Path, body: bytes) -> None:
    with pytest.raises(InvalidAvatarImageError):
        avatars.set("dev", body)
    assert not (folder / AVATAR_FILENAME).exists()


def test_too_large_rejected_before_decoding(
    avatars: AgentAvatars, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: object, **_k: object) -> None:
        raise AssertionError("no debe decodificar")

    monkeypatch.setattr(avatar_module.Image, "open", boom)
    with pytest.raises(AvatarTooLargeError) as caught:
        avatars.set("dev", b"\0" * (MAX_AVATAR_BYTES + 1))
    assert caught.value.limit_bytes == 2 * 1024 * 1024
    assert list(folder.iterdir()) == []


def test_too_many_pixels_rejected(
    avatars: AgentAvatars, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(avatar_module, "MAX_SOURCE_PIXELS", 1000)
    with pytest.raises(InvalidAvatarImageError):
        avatars.set("dev", _png((64, 64)))
    assert list(folder.iterdir()) == []


@pytest.mark.parametrize("agent_id", ["ghost", "sub-agent"])
def test_unknown_agent_is_not_found(avatars: AgentAvatars, agent_id: str) -> None:
    for call in (
        lambda: avatars.get(agent_id),
        lambda: avatars.version(agent_id),
        lambda: avatars.set(agent_id, _png()),
        lambda: avatars.remove(agent_id),
    ):
        with pytest.raises(AgentNotFoundError):
            call()


def test_get_and_version_none_without_avatar(avatars: AgentAvatars) -> None:
    assert avatars.get("dev") is None
    assert avatars.version("dev") is None


def test_remove_deletes_once(avatars: AgentAvatars, folder: Path) -> None:
    avatars.set("dev", _png())
    assert avatars.remove("dev") is True
    assert not (folder / AVATAR_FILENAME).exists()
    assert avatars.remove("dev") is False
    assert avatars.get("dev") is None


def test_failed_write_keeps_previous_and_leaves_no_temp(
    avatars: AgentAvatars, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    previous = avatars.set("dev", _png())

    def fail(*_a: object, **_k: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(avatar_module.os, "replace", fail)
    with pytest.raises(OSError):
        avatars.set("dev", _png(color=(0, 0, 255)))
    assert avatars.version("dev") == previous
    assert [p.name for p in folder.iterdir()] == [AVATAR_FILENAME]
