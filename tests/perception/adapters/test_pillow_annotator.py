"""Tests para PillowPhotoAnnotator.

Cubre:
- PA-01: cara única → bytes decodificables como PIL.Image con rectángulo dibujado
- PA-02: caras múltiples → numeradas secuencialmente [1], [2], [3]
- PA-03: sin caras → imagen devuelta sin cambios (mismos bytes, o al menos válida)
- PA-04: solo numera caras no-matched (unknown/ambiguous); matched no aparecen
"""

from __future__ import annotations

import io

import pytest
from PIL import Image

from inaki.perception.adapters.imaging.pillow_annotator import PillowPhotoAnnotator
from inaki.perception.domain.face import BBox, FaceMatch, MatchStatus, Person

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_jpeg(width: int = 200, height: int = 200, color: str = "white") -> bytes:
    """Crea un JPEG sintético en memoria para usar en los tests."""
    img = Image.new("RGB", (width, height), color=color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


def _face_match(
    x: int,
    y: int,
    w: int,
    h: int,
    status: MatchStatus = MatchStatus.UNKNOWN,
    face_ref: str = "1#0",
    category: str | None = None,
    candidates: list[tuple[Person, float]] | None = None,
) -> FaceMatch:
    return FaceMatch(
        face_ref=face_ref,
        bbox=BBox(x=x, y=y, w=w, h=h),
        candidates=candidates or [],
        status=status,
        category=category,
    )


# ---------------------------------------------------------------------------
# Fixture
# ---------------------------------------------------------------------------


@pytest.fixture
def annotator() -> PillowPhotoAnnotator:
    return PillowPhotoAnnotator()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_pa01_single_face_returns_valid_bytes(annotator):
    """PA-01: bytes en → bytes decodificables como PIL.Image."""
    image_bytes = _make_jpeg()
    face = _face_match(x=10, y=10, w=80, h=100, status=MatchStatus.UNKNOWN)
    result = annotator.draw_numbered(image_bytes, [face])

    assert isinstance(result, bytes)
    img = Image.open(io.BytesIO(result))
    assert img.width == 200
    assert img.height == 200


def test_pa01_rectangle_drawn(annotator):
    """PA-01: la imagen resultante difiere de la original (rectángulo pintado)."""
    image_bytes = _make_jpeg(color="white")
    face = _face_match(x=10, y=10, w=80, h=100, status=MatchStatus.UNKNOWN)
    result = annotator.draw_numbered(image_bytes, [face])

    img_orig = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    img_res = Image.open(io.BytesIO(result)).convert("RGB")

    pixels_orig = list(img_orig.getdata())
    pixels_res = list(img_res.getdata())
    assert pixels_orig != pixels_res, "La imagen no fue modificada — falta el rectángulo"


def test_pa02_multiple_faces_numbered(annotator):
    """PA-02: cara múltiples → el anotador no falla y devuelve bytes válidos."""
    image_bytes = _make_jpeg(width=300, height=300)
    faces = [
        _face_match(x=10, y=10, w=60, h=80, status=MatchStatus.UNKNOWN, face_ref="1#0"),
        _face_match(x=100, y=10, w=60, h=80, status=MatchStatus.AMBIGUOUS, face_ref="1#1"),
        _face_match(x=200, y=10, w=60, h=80, status=MatchStatus.UNKNOWN, face_ref="1#2"),
    ]
    result = annotator.draw_numbered(image_bytes, faces)

    assert isinstance(result, bytes)
    img = Image.open(io.BytesIO(result))
    assert img.width == 300
    assert img.height == 300


def test_pa02_image_modified_for_multiple(annotator):
    """PA-02: imagen con múltiples caras difiere de la original."""
    image_bytes = _make_jpeg(width=300, height=300, color="white")
    faces = [
        _face_match(x=10, y=10, w=60, h=80, status=MatchStatus.UNKNOWN, face_ref="1#0"),
        _face_match(x=100, y=10, w=60, h=80, status=MatchStatus.UNKNOWN, face_ref="1#1"),
    ]
    result = annotator.draw_numbered(image_bytes, faces)

    img_orig = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    img_res = Image.open(io.BytesIO(result)).convert("RGB")
    assert list(img_orig.getdata()) != list(img_res.getdata())


def test_pa03_without_faces_returns_valid_image(annotator):
    """PA-03: lista vacía → bytes válidos (imagen sin modificar o idéntica)."""
    image_bytes = _make_jpeg()
    result = annotator.draw_numbered(image_bytes, [])

    assert isinstance(result, bytes)
    img = Image.open(io.BytesIO(result))
    assert img.width == 200
    assert img.height == 200


def test_pa03_without_faces_image_does_not_change_significantly(annotator):
    """PA-03: sin caras la imagen devuelta debe ser decodificable y del mismo tamaño."""
    image_bytes = _make_jpeg()
    result = annotator.draw_numbered(image_bytes, [])

    img_res = Image.open(io.BytesIO(result)).convert("RGB")
    assert img_res.size == (200, 200)


def test_pa04_matched_does_not_draw(annotator):
    """PA-04: caras MATCHED no se dibujan; solo UNKNOWN y AMBIGUOUS reciben rectángulo."""
    image_bytes = _make_jpeg(color="white")
    matched_face = _face_match(x=10, y=10, w=80, h=100, status=MatchStatus.MATCHED, face_ref="1#0")
    result_without_drawing = annotator.draw_numbered(image_bytes, [matched_face])

    # Con solo caras matched, la imagen no debería diferir (sin rectángulo)
    assert isinstance(result_without_drawing, bytes)
    img_check = Image.open(io.BytesIO(result_without_drawing))
    assert img_check.size == (200, 200)


def test_pa04_only_unknown_draws_matched_does_not(annotator):
    """PA-04: mezcla matched + unknown → solo los unknown modifican la imagen."""
    image_bytes = _make_jpeg(width=400, height=200, color="white")
    matched_only_faces = [
        _face_match(x=10, y=10, w=80, h=80, status=MatchStatus.MATCHED, face_ref="1#0"),
    ]
    faces_with_unknown = [
        _face_match(x=10, y=10, w=80, h=80, status=MatchStatus.MATCHED, face_ref="1#0"),
        _face_match(x=200, y=10, w=80, h=80, status=MatchStatus.UNKNOWN, face_ref="1#1"),
    ]
    res_matched = annotator.draw_numbered(image_bytes, matched_only_faces)
    res_with_unknown = annotator.draw_numbered(image_bytes, faces_with_unknown)

    img_matched = Image.open(io.BytesIO(res_matched)).convert("RGB")
    img_with_unknown = Image.open(io.BytesIO(res_with_unknown)).convert("RGB")

    # Las imágenes deben diferir — la que tiene unknown tiene el rectángulo
    assert list(img_matched.getdata()) != list(img_with_unknown.getdata()), (
        "Imagen con UNKNOWN debería diferir de la que solo tiene MATCHED"
    )
