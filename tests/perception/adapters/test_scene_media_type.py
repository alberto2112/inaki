"""Tests de la detección de media type por magic bytes (paquete scene)."""

from __future__ import annotations

import pytest

from inaki.perception.adapters.scene._media_type import detect_media_type
from inaki.shared.errors import SceneDescriptionError


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (b"\xff\xd8\xff\xe0resto", "image/jpeg"),
        (b"\x89PNG\r\n\x1a\nresto", "image/png"),
        (b"GIF87aresto", "image/gif"),
        (b"GIF89aresto", "image/gif"),
        (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "image/webp"),
    ],
)
def test_detects_supported_formats(header: bytes, expected: str) -> None:
    assert detect_media_type(header) == expected


@pytest.mark.parametrize(
    "header",
    [b"", b"BM\x00\x00bitmap", b"RIFF\x00\x00\x00\x00WAVEfmt ", b"%PDF-1.7"],
)
def test_unsupported_format_raises_error_with_header(header: bytes) -> None:
    with pytest.raises(SceneDescriptionError, match="no soportado"):
        detect_media_type(header)
